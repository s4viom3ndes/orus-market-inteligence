// Agenda e executa os jobs do pipeline em Containers da Cloudflare.
//
// Dois containers, separados pelo que cada job precisa:
//   ColetaML  lite (1/16 vCPU, 256 MiB): jobs que chamam a API do Mercado Livre e
//             renovam o token. Uma instancia so, nomeada "ml": o refresh_token e
//             single-use, entao dois desses jobs nunca rodam juntos.
//   CargaD1   basic (1/4 vCPU, 1 GiB): R2 -> D1, que le Parquet inteiro em memoria.
//
// Cada container sobe, roda um job e sai. Nao ha instancia parada esperando.
import { DurableObject } from "cloudflare:workers";

// Horarios em UTC. Os jobs do ML ficam 20 min separados: o ranking leva ~8 min e
// o limite de um cron e 15 min de relogio.
const AGENDA = {
  "0 3 * * *": { job: "collect_ranking" },
  "20 3 * * *": { job: "collect_trends" },
  "40 3 * * 1": { job: "discover_categories", args: "--max-depth 2" },
  "30 5 * * *": { job: "load_d1", args: "--orcamento 90000" },
};
const JOBS_ML = new Set(["collect_ranking", "collect_trends", "discover_categories"]);
const JOBS_D1 = new Set(["load_d1"]);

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

  // Recusa um segundo job enquanto o primeiro roda, em vez de enfileirar: dois
  // jobs do ML juntos quebram o token, e um cron atrasado nao deve empurrar o outro.
  run(job, args = "") {
    if (this.atual || this.ctx.container.running) {
      throw new Error(`ocupado: ${job} nao iniciou porque outro job esta rodando`);
    }
    this.atual = this.executar(job, args).finally(() => { this.atual = undefined; });
    return this.atual;
  }

  async executar(job, args) {
    const c = this.ctx.container;
    const inicio = Date.now();
    c.start({
      image: c.images.base,
      instance: this.instancia,
      enableInternet: true,
      env: { ...pick(this.env, this.vars), JOB: job, JOB_ARGS: args },
    });
    try {
      await c.monitor();
      return { job, ok: true, seg: Math.round((Date.now() - inicio) / 1000) };
    } catch (e) {
      // O proprio job grava o detalhe em state/job_status/ no R2.
      console.error(`${job} terminou com erro: ${e}`);
      return { job, ok: false, seg: Math.round((Date.now() - inicio) / 1000), erro: String(e).slice(0, 300) };
    }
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

function despachar(env, job, args) {
  if (JOBS_ML.has(job)) return env.COLETA_ML.getByName("ml").run(job, args);
  if (JOBS_D1.has(job)) return env.CARGA_D1.getByName("d1").run(job, args);
  throw new Error(`job desconhecido: ${job}`);
}

export default {
  // Execucao manual: POST /run/<job> com o header x-chave. Sem a chave, 404.
  async fetch(req, env) {
    const m = new URL(req.url).pathname.match(/^\/run\/([a-z_]+)$/);
    if (req.method !== "POST" || !m || !env.RUN_KEY || req.headers.get("x-chave") !== env.RUN_KEY) {
      return new Response("nao encontrado", { status: 404 });
    }
    const args = new URL(req.url).searchParams.get("args") ?? AGENDA_ARGS[m[1]] ?? "";
    try {
      return Response.json(await despachar(env, m[1], args));
    } catch (e) {
      return Response.json({ job: m[1], ok: false, erro: String(e) }, { status: 409 });
    }
  },

  async scheduled(controller, env, ctx) {
    const item = AGENDA[controller.cron];
    if (!item) throw new Error(`cron sem job: ${controller.cron}`);
    const r = await despachar(env, item.job, item.args ?? "");
    console.log(JSON.stringify(r));
    if (!r.ok) throw new Error(`${item.job} falhou`);
  },
};

const AGENDA_ARGS = Object.fromEntries(Object.values(AGENDA).map((a) => [a.job, a.args ?? ""]));
