// Agenda e executa os jobs do pipeline em Containers da Cloudflare.
//
// Dois containers, separados pelo que cada job precisa:
//   ColetaML  lite (1/16 vCPU, 256 MiB): jobs que chamam a API do Mercado Livre e
//             renovam o token. Um unico Durable Object ("ml"): o refresh_token e
//             single-use, entao dois desses jobs nunca rodam juntos.
//   CargaD1   basic (1/4 vCPU, 1 GiB): R2 -> D1, que le Parquet inteiro em memoria.
//
// Cada container sobe, roda um job e sai. Nenhum pode ficar ligado esquecido, e
// cada trava abaixo funciona sozinha se as outras falharem:
//   1. timeout do Linux no proprio container (Dockerfile): o processo morre no prazo.
//   2. alarme do Durable Object, marcado na largada: destroi o container no prazo,
//      mesmo que a invocacao que o iniciou tenha morrido.
//   3. varredura a cada 30 min (cron): destroi container rodando alem do prazo.
//   4. vigia externo no GitHub Actions (workflow vigia-cloudflare): GET /status e,
//      se algo estiver ligado fora de hora, POST /parar e falha o workflow.
//   + inactivity timeout curto: se o Durable Object ficar ocioso, o container para.
import { DurableObject, WorkerEntrypoint } from "cloudflare:workers";

// Horarios em UTC. Os jobs do ML ficam 20 min separados: o ranking leva ~8 min e
// o limite de um cron e 15 min de relogio. `limite` e o prazo do job em segundos.
const AGENDA = {
  "0 3 * * *": { job: "collect_ranking", limite: 780 },
  "20 3 * * *": { job: "collect_trends", limite: 300 },
  "40 3 * * 1": { job: "discover_categories", args: "--max-depth 2", limite: 600 },
  "30 5 * * *": { job: "load_d1", args: "--orcamento 90000", limite: 600 },
};
const VARREDURA = "*/30 * * * *";
const POR_JOB = Object.fromEntries(Object.values(AGENDA).map((a) => [a.job, a]));
const JOBS_ML = new Set(["collect_ranking", "collect_trends", "discover_categories"]);
const JOBS_D1 = new Set(["load_d1"]);
const FOLGA_ALARME_S = 60;
const INATIVIDADE_MS = 60_000;

const ML_VARS = ["ML_APP_ID", "ML_CLIENT_SECRET", "ML_REDIRECT_URI", "ML_WEBHOOK_SECRET"];
const R2_VARS = ["R2_ENDPOINT", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET"];
const D1_VARS = ["D1_API_TOKEN", "D1_ACCOUNT_ID", "D1_DATABASE_ID"];

function pick(env, names) {
  const out = {};
  for (const n of names) if (env[n]) out[n] = env[n];
  return out;
}

class Job extends DurableObject {
  instancia = "lite";
  vars = [];
  atual;

  constructor(ctx, env) {
    super(ctx, env);
    // Depois de um deploy ou reinicio o Durable Object volta sem inactivity timeout.
    if (ctx.container?.running) {
      ctx.blockConcurrencyWhile(() => ctx.container.setInactivityTimeout(INATIVIDADE_MS));
    }
  }

  // Recusa um segundo job enquanto o primeiro roda, em vez de enfileirar: dois
  // jobs do ML juntos quebram o token, e um cron atrasado nao deve empurrar o outro.
  run(job, args, limite) {
    if (this.atual || this.ctx.container.running) {
      throw new Error(`ocupado: ${job} nao iniciou porque outro job esta rodando`);
    }
    this.atual = this.executar(job, args, limite).finally(() => {
      this.atual = undefined;
    });
    return this.atual;
  }

  async executar(job, args, limite) {
    const c = this.ctx.container;
    const inicio = Date.now();
    await this.ctx.storage.put("execucao", { job, inicio, prazo: inicio + limite * 1000 });
    await this.ctx.storage.setAlarm(inicio + (limite + FOLGA_ALARME_S) * 1000);
    let r;
    try {
      c.start({
        image: c.images.base,
        instance: this.instancia,
        enableInternet: true,
        env: { ...pick(this.env, this.vars), JOB: job, JOB_ARGS: args, JOB_TIMEOUT: String(limite) },
      });
      await c.setInactivityTimeout(INATIVIDADE_MS);
      await c.monitor();
      r = { job, ok: true };
    } catch (e) {
      // O proprio job grava o detalhe em state/job_status/ no R2.
      r = { job, ok: false, erro: String(e).slice(0, 300) };
    } finally {
      await this.ctx.storage.deleteAlarm();
      await this.ctx.storage.delete("execucao");
    }
    r.seg = Math.round((Date.now() - inicio) / 1000);
    if (!r.ok) console.error(`${job} terminou com erro: ${r.erro}`);
    return r;
  }

  // Trava 2: dispara se o job passar do prazo, ou se a invocacao que o iniciou
  // morreu sem chegar ao finally.
  async alarm() {
    await this.parar("alarme: prazo do job estourado");
  }

  // Trava 3 e pedido manual. Com `soVencido`, so para o que passou do prazo; um
  // container rodando sem registro de execucao conta como vencido.
  async parar(motivo, soVencido = false) {
    const c = this.ctx.container;
    const ex = await this.ctx.storage.get("execucao");
    if (!c.running) {
      await this.ctx.storage.delete("execucao");
      return { rodando: false };
    }
    if (soVencido && ex && Date.now() < ex.prazo) return { rodando: true, dentro_do_prazo: true, ...ex };
    console.error(`destruindo container (${motivo}) ${JSON.stringify(ex ?? {})}`);
    try {
      c.signal(15);
    } catch {}
    await scheduler.wait(15_000);
    if (c.running) await c.destroy(motivo);
    await this.ctx.storage.delete("execucao");
    return { rodando: false, parado: true, motivo, ...(ex ?? {}) };
  }

  async status() {
    return { rodando: this.ctx.container.running, execucao: (await this.ctx.storage.get("execucao")) ?? null };
  }
}

export class ColetaML extends Job {
  instancia = "lite";
  vars = [...ML_VARS, ...R2_VARS];
}

export class CargaD1 extends Job {
  instancia = "basic";
  vars = [...R2_VARS, ...D1_VARS];
}

const instancias = (env) => ({ ml: env.COLETA_ML.getByName("ml"), d1: env.CARGA_D1.getByName("d1") });

function despachar(env, job, args) {
  const cfg = POR_JOB[job];
  if (!cfg) throw new Error(`job desconhecido: ${job}`);
  const { ml, d1 } = instancias(env);
  const alvo = JOBS_ML.has(job) ? ml : JOBS_D1.has(job) ? d1 : null;
  if (!alvo) throw new Error(`job sem container: ${job}`);
  return alvo.run(job, args ?? cfg.args ?? "", cfg.limite);
}

async function emTodos(env, fn) {
  const out = {};
  for (const [nome, stub] of Object.entries(instancias(env))) {
    try {
      out[nome] = await fn(stub);
    } catch (e) {
      out[nome] = { erro: String(e).slice(0, 200) };
    }
  }
  return out;
}

// Contagens que o painel mostra. Lista fechada: campo novo no status nao vaza sozinho.
const CONTAGENS = [
  "categories_ok", "categories_sem_ranking", "categories_falha", "rows", "products", "products_falha",
  "ofertas_http_status", "leaves", "escritas_previstas", "escritas_medidas",
];

function resumirStatus(s) {
  const counts = {};
  for (const k of CONTAGENS) if (typeof s?.counts?.[k] === "number") counts[k] = s.counts[k];
  return {
    inicio: s?.started_at_iso ?? null,
    fim: s?.finished_at_iso ?? null,
    duracao_s: typeof s?.duration_sec === "number" ? s.duration_sec : null,
    status: s?.status ?? null,
    erro: s?.error ? String(s.error).slice(0, 300) : null,
    counts,
  };
}

// Leitura do pipeline para o painel de operacao, por service binding (sem URL publica). So
// consulta: nao dispara nem para job, e do R2 so sai o resumo de state/job_status/, nunca o
// resto do bucket (state/tokens.json mora la) nem o traceback.
export class Leitura extends WorkerEntrypoint {
  async estado() {
    const jobs = await Promise.all(
      Object.entries(AGENDA).map(async ([cron, { job, limite }]) => {
        const base = { job, cron, limite_s: limite };
        try {
          const o = await this.env.ESTADO.get(`state/job_status/${job}_latest.json`);
          return { ...base, ultima: o ? resumirStatus(await o.json()) : null };
        } catch (e) {
          return { ...base, ultima: null, falha_leitura: String(e).slice(0, 200) };
        }
      }),
    );
    return { jobs, containers: await emTodos(this.env, (s) => s.status()) };
  }
}

export default {
  // Rotas protegidas pelo header x-chave (RUN_KEY). Sem a chave, 404.
  //   POST /run/<job>   executa um job agora (args opcional na query)
  //   GET  /status      se ha container rodando e desde quando
  //   POST /parar       destroi os containers que estiverem rodando
  async fetch(req, env) {
    if (!env.RUN_KEY || req.headers.get("x-chave") !== env.RUN_KEY) {
      return new Response("nao encontrado", { status: 404 });
    }
    const url = new URL(req.url);
    if (req.method === "GET" && url.pathname === "/status") {
      return Response.json(await emTodos(env, (s) => s.status()));
    }
    if (req.method === "POST" && url.pathname === "/parar") {
      return Response.json(await emTodos(env, (s) => s.parar("pedido manual ou vigia externo")));
    }
    // digito no nome: load_d1
    const m = url.pathname.match(/^\/run\/([a-z0-9_]+)$/);
    if (req.method === "POST" && m) {
      try {
        return Response.json(await despachar(env, m[1], url.searchParams.get("args")));
      } catch (e) {
        return Response.json({ job: m[1], ok: false, erro: String(e) }, { status: 409 });
      }
    }
    return new Response("nao encontrado", { status: 404 });
  },

  async scheduled(controller, env) {
    if (controller.cron === VARREDURA) {
      const r = await emTodos(env, (s) => s.parar("varredura: container alem do prazo", true));
      if (Object.values(r).some((x) => x.parado)) console.error(`varredura parou container: ${JSON.stringify(r)}`);
      return;
    }
    const item = AGENDA[controller.cron];
    if (!item) throw new Error(`cron sem job: ${controller.cron}`);
    const r = await despachar(env, item.job, item.args ?? "");
    console.log(JSON.stringify(r));
    if (!r.ok) throw new Error(`${item.job} falhou`);
  },
};
