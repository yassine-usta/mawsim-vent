// Essais sans réseau du minuteur : node --test cloudflare/minuteur/test
import assert from "node:assert/strict";
import { test } from "node:test";

import { ATTENTE_MINUTES, MAX_ESSAIS, decider, heure, tour } from "../src/minuteur.js";

const MAINTENANT = new Date("2026-11-22T10:00:00Z");
const icon = (ref, completed = true) => ({ completed, reference_time: ref });
const index = (run, dust = "2026-11-22T00:00Z", uv = "2026-11-22T00:00Z") => ({ run, layers: { dust: { run: dust }, uv: { run: uv } } });
const passage = (titre, minutes, status = "completed", conclusion = "success") => ({
  display_title: titre, status, conclusion, created_at: new Date(MAINTENANT.getTime() - minutes * 60e3).toISOString(),
});
const CAMS = icon("2026-11-22T00:00:00Z");

test("les heures prennent la forme de l'index", () => {
  assert.equal(heure("2026-11-22T06:00:00Z"), "2026-11-22T06:00Z");
  assert.equal(heure("2026-11-22T06:00Z"), "2026-11-22T06:00Z");
  assert.equal(heure(undefined), null);
});

test("un calcul complet d'ICON plus récent que l'index est lancé, sans forcer", () => {
  const d = decider({ icon: icon("2026-11-22T06:00:00Z"), cams: CAMS, index: index("2026-11-22T00:00Z"), passages: [], maintenant: MAINTENANT });
  assert.equal(d.action, "lancer");
  assert.equal(d.cle, "icon 2026-11-22T06:00Z");
  assert.equal(d.forcer, false);
});

test("un calcul pas encore complet n'est pas lancé", () => {
  const d = decider({ icon: icon("2026-11-22T06:00:00Z", false), cams: CAMS, index: index("2026-11-22T00:00Z"), passages: [], maintenant: MAINTENANT });
  assert.equal(d.action, "rien");
});

test("un calcul déjà en ligne ne lance rien", () => {
  const d = decider({ icon: icon("2026-11-22T06:00:00Z"), cams: CAMS, index: index("2026-11-22T06:00Z"), passages: [], maintenant: MAINTENANT });
  assert.equal(d.action, "rien");
});

test("un index plus récent que latest.json ne lance rien", () => {
  const d = decider({ icon: icon("2026-11-22T00:00:00Z"), cams: CAMS, index: index("2026-11-22T06:00Z"), passages: [], maintenant: MAINTENANT });
  assert.equal(d.action, "rien");
});

test("sans index publié (premier passage, ou index injoignable), le calcul complet est lancé", () => {
  const d = decider({ icon: icon("2026-11-22T06:00:00Z"), cams: CAMS, index: null, passages: [], maintenant: MAINTENANT });
  assert.equal(d.action, "lancer");
});

test("Open-Meteo injoignable : rien", () => {
  const d = decider({ icon: null, cams: null, index: index("2026-11-22T00:00Z"), passages: [], maintenant: MAINTENANT });
  assert.equal(d.action, "rien");
});

for (const status of ["queued", "in_progress", "waiting", "requested", "pending"]) {
  test(`un passage ${status} n'est jamais doublé`, () => {
    const d = decider({ icon: icon("2026-11-22T06:00:00Z"), cams: CAMS, index: index("2026-11-22T00:00Z"),
      passages: [passage("Vent", 3, status, null)], maintenant: MAINTENANT });
    assert.equal(d.action, "attendre");
  });
}

test(`pas plus de ${MAX_ESSAIS} essais pour un même calcul, échecs ou succès`, () => {
  const passages = [passage("Vent, icon 2026-11-22T06:00Z", 40, "completed", "failure"), passage("Vent, icon 2026-11-22T06:00Z", 120, "completed", "success")];
  const d = decider({ icon: icon("2026-11-22T06:00:00Z"), cams: CAMS, index: index("2026-11-22T00:00Z"), passages, maintenant: MAINTENANT });
  assert.equal(d.action, "abandon");
});

test(`un second essai attend ${ATTENTE_MINUTES} minutes après le premier`, () => {
  const tot = [passage("Vent, icon 2026-11-22T06:00Z", 10, "completed", "failure")];
  assert.equal(decider({ icon: icon("2026-11-22T06:00:00Z"), cams: CAMS, index: index("2026-11-22T00:00Z"), passages: tot, maintenant: MAINTENANT }).action, "attendre");
  const tard = [passage("Vent, icon 2026-11-22T06:00Z", ATTENTE_MINUTES + 1, "completed", "failure")];
  assert.equal(decider({ icon: icon("2026-11-22T06:00:00Z"), cams: CAMS, index: index("2026-11-22T00:00Z"), passages: tard, maintenant: MAINTENANT }).action, "lancer");
});

test("les essais d'un autre calcul ou trop anciens ne comptent pas", () => {
  const passages = [passage("Vent, icon 2026-11-22T00:00Z", 60, "completed", "failure"), passage("Vent, icon 2026-11-22T00:00Z", 90, "completed", "failure"),
    passage("Vent, icon 2026-11-22T06:00Z", 13 * 60, "completed", "failure"), passage("Vent, icon 2026-11-22T06:00Z", 14 * 60, "completed", "failure")];
  const d = decider({ icon: icon("2026-11-22T06:00:00Z"), cams: CAMS, index: index("2026-11-22T00:00Z"), passages, maintenant: MAINTENANT });
  assert.equal(d.action, "lancer");
});

test("un calcul de CAMS plus récent que la poussière ou l'UV publiés force un passage", () => {
  const d = decider({ icon: icon("2026-11-22T06:00:00Z"), cams: icon("2026-11-22T12:00:00Z"), index: index("2026-11-22T06:00Z", "2026-11-22T00:00Z", "2026-11-22T12:00Z"),
    passages: [], maintenant: MAINTENANT });
  assert.equal(d.action, "lancer");
  assert.equal(d.cle, "cams 2026-11-22T12:00Z");
  assert.equal(d.forcer, true);
});

test("une famille de CAMS absente de l'index compte comme en retard", () => {
  const sansUv = { run: "2026-11-22T06:00Z", layers: { dust: { run: "2026-11-22T12:00Z" } } };
  const d = decider({ icon: icon("2026-11-22T06:00:00Z"), cams: icon("2026-11-22T12:00:00Z"), index: sansUv, passages: [], maintenant: MAINTENANT });
  assert.equal(d.cle, "cams 2026-11-22T12:00Z");
});

test("CAMS à jour et ICON à jour : rien", () => {
  const d = decider({ icon: icon("2026-11-22T06:00:00Z"), cams: icon("2026-11-22T00:00:00Z"), index: index("2026-11-22T06:00Z"), passages: [], maintenant: MAINTENANT });
  assert.equal(d.action, "rien");
});

test("ICON passe avant CAMS", () => {
  const d = decider({ icon: icon("2026-11-22T12:00:00Z"), cams: icon("2026-11-22T12:00:00Z"), index: index("2026-11-22T06:00Z"), passages: [], maintenant: MAINTENANT });
  assert.equal(d.cle, "icon 2026-11-22T12:00Z");
});

// Un tour entier, avec de faux serveurs : aucune requête ne sort.
function fauxServeurs({ latest, cams, publie, passages, statutLancement = 204 }) {
  const appels = [];
  const repondre = (corps, status = 200) => new Response(JSON.stringify(corps), { status, headers: { "Content-Type": "application/json" } });
  globalThis.fetch = async (url, options = {}) => {
    appels.push({ url: String(url), options });
    if (url.endsWith("/modele_essai/latest.json")) return repondre(latest);
    if (url.endsWith("/cams_essai/latest.json")) return repondre(cams);
    if (url.includes("/runs?")) return passages instanceof Response ? passages : repondre({ workflow_runs: passages });
    if (url.endsWith("/dispatches")) return new Response(null, { status: statutLancement });
    throw new Error(`adresse inattendue : ${url}`);
  };
  const env = {
    SOURCE: "https://source.test/data_spatial", MODELE: "modele_essai", MODELE_CAMS: "cams_essai", GITHUB_API: "https://github.test", BRANCHE: "main", WORKFLOW: "vent.yml",
    GITHUB_TOKEN: "jeton-de-test", DEPOT: "proprietaire/depot",
    INDEX: { fetch: async () => (publie ? repondre(publie) : new Response("absent", { status: 404 })) },
  };
  return { appels, env };
}

test("un tour lance vent.yml avec la clé du calcul et le jeton", async () => {
  const { appels, env } = fauxServeurs({ latest: icon("2026-11-22T06:00:00Z"), cams: CAMS, publie: index("2026-11-22T00:00Z"), passages: [] });
  const d = await tour(env, MAINTENANT);
  assert.equal(d.action, "lancer");
  const lancement = appels.find((a) => a.url.endsWith("/dispatches"));
  assert.equal(lancement.url, "https://github.test/repos/proprietaire/depot/actions/workflows/vent.yml/dispatches");
  assert.equal(lancement.options.method, "POST");
  assert.equal(lancement.options.headers.Authorization, "Bearer jeton-de-test");
  assert.ok(lancement.options.headers["User-Agent"]);
  assert.deepEqual(JSON.parse(lancement.options.body), { ref: "main", inputs: { forcer: "false", calcul: "icon 2026-11-22T06:00Z" } });
});

test("un tour à jour ne lance rien", async () => {
  const { appels, env } = fauxServeurs({ latest: icon("2026-11-22T06:00:00Z"), cams: CAMS, publie: index("2026-11-22T06:00Z"), passages: [] });
  assert.equal((await tour(env, MAINTENANT)).action, "rien");
  assert.ok(!appels.some((a) => a.url.endsWith("/dispatches")));
});

test("un lancement refusé par GitHub est une erreur (visible dans les journaux du Worker)", async () => {
  const { env } = fauxServeurs({ latest: icon("2026-11-22T06:00:00Z"), cams: CAMS, publie: index("2026-11-22T00:00Z"), passages: [], statutLancement: 403 });
  await assert.rejects(tour(env, MAINTENANT), /refusé par GitHub : 403/);
});

test("sans secrets, le tour s'arrête avant toute requête", async () => {
  const { appels, env } = fauxServeurs({ latest: icon("2026-11-22T06:00:00Z"), cams: CAMS, publie: null, passages: [] });
  delete env.GITHUB_TOKEN;
  await assert.rejects(tour(env, MAINTENANT), /secrets/);
  assert.equal(appels.length, 0);
});

test("l'entrée du Worker n'exporte que son gestionnaire (workerd refuse tout autre export)", async () => {
  const entree = await import("../src/index.js");
  assert.deepEqual(Object.keys(entree), ["default"]);
  assert.equal(typeof entree.default.scheduled, "function");
});

test("le modèle lu est celui des variables du Worker, pas une valeur écrite dans le code", async () => {
  const { appels, env } = fauxServeurs({ latest: icon("2026-11-22T06:00:00Z"), cams: CAMS, publie: index("2026-11-22T06:00Z"), passages: [] });
  await tour(env, MAINTENANT);
  assert.ok(appels.some((a) => a.url === "https://source.test/data_spatial/modele_essai/latest.json"));
  assert.ok(appels.some((a) => a.url === "https://source.test/data_spatial/cams_essai/latest.json"));
});

for (const statut of [401, 403, 500]) {
  test(`une liste des passages en erreur (${statut}) arrête le tour sans rien lancer`, async () => {
    const erreur = new Response("refus", { status: statut });
    const { appels, env } = fauxServeurs({ latest: icon("2026-11-22T06:00:00Z"), cams: CAMS, publie: index("2026-11-22T00:00Z"), passages: erreur });
    await assert.rejects(tour(env, MAINTENANT), new RegExp(`liste des passages : ${statut}`));
    assert.ok(!appels.some((a) => a.url.endsWith("/dispatches")));
  });
}

test("des passages sans titre ou mal datés ne comptent pas comme essais et ne font pas planter", () => {
  const passages = [{ status: "completed", conclusion: "failure" }, { status: "completed", display_title: "Vent, icon 2026-11-22T06:00Z", created_at: "pas une date" }];
  const d = decider({ icon: icon("2026-11-22T06:00:00Z"), cams: CAMS, index: index("2026-11-22T00:00Z"), passages, maintenant: MAINTENANT });
  assert.equal(d.action, "lancer");
});

// --- stations.yml : lancé aussi par le minuteur, par ses propres décisions -------------------------------------------------------------

import { ECART_STATIONS_MINUTES, FENETRES_STATIONS, dansFenetreStations, deciderStations } from "../src/minuteur.js";

const A = (minute, heureUtc = 10) => new Date(Date.UTC(2026, 11, 2, heureUtc, minute));
const passageStations = (minutes, maintenant, status = "completed", event = "schedule") => ({
  status, conclusion: status === "completed" ? "success" : null, event, display_title: "Stations",
  created_at: new Date(maintenant.getTime() - minutes * 60e3).toISOString(),
});

test("les fenêtres des stations : de :20 à :34 et de :50 à :04, bornes comprises", () => {
  assert.deepEqual(FENETRES_STATIONS, [[20, 34], [50, 4]]);
  const dedans = [20, 25, 30, 34, 50, 55, 0, 4];
  const dehors = [5, 10, 15, 19, 35, 40, 45, 49];
  for (const m of dedans) assert.equal(dansFenetreStations(A(m)), true, `:${m}`);
  for (const m of dehors) assert.equal(dansFenetreStations(A(m)), false, `:${m}`);
});

test("hors fenêtre, rien n'est lancé, même sans aucun passage", () => {
  const d = deciderStations({ passages: [], maintenant: A(40) });
  assert.equal(d.action, "rien");
  assert.match(d.raison, /hors fenêtre/);
});

test("dans la fenêtre et sans passage, stations.yml est lancé", () => {
  assert.equal(deciderStations({ passages: [], maintenant: A(25) }).action, "lancer");
  assert.equal(deciderStations({ passages: [], maintenant: A(55) }).action, "lancer");
  assert.equal(deciderStations({ passages: [], maintenant: A(0, 11) }).action, "lancer");
});

for (const status of ["queued", "in_progress", "waiting", "requested", "pending"]) {
  test(`un passage de stations ${status} n'est pas doublé, même commencé il y a plus de ${ECART_STATIONS_MINUTES} minutes`, () => {
    const maintenant = A(25);
    // Plus vieux que l'écart, mais pas encore tenu pour perdu (voir les passages fantômes, plus bas).
    const d = deciderStations({ passages: [passageStations(PERDU_EN_FILE_MINUTES - 1, maintenant, status)], maintenant });
    assert.equal(d.action, "attendre");
  });
}

test(`un passage commencé il y a moins de ${ECART_STATIONS_MINUTES} minutes fait attendre, quel que soit son déclencheur`, () => {
  const maintenant = A(30);
  for (const event of ["schedule", "workflow_dispatch", "push"]) {
    const d = deciderStations({ passages: [passageStations(ECART_STATIONS_MINUTES - 1, maintenant, "completed", event)], maintenant });
    assert.equal(d.action, "attendre", event);
  }
});

test(`un passage commencé il y a ${ECART_STATIONS_MINUTES} minutes ou plus ne retient plus`, () => {
  const maintenant = A(25);
  assert.equal(deciderStations({ passages: [passageStations(ECART_STATIONS_MINUTES + 1, maintenant)], maintenant }).action, "lancer");
  assert.equal(deciderStations({ passages: [passageStations(ECART_STATIONS_MINUTES, maintenant)], maintenant }).action, "lancer");
});

test("la planification de GitHub qui a tourné à :22 retient le minuteur de :25 : pas de doublon", () => {
  const maintenant = A(25);
  const planifie = passageStations(3, maintenant, "in_progress", "schedule");
  assert.equal(deciderStations({ passages: [planifie], maintenant }).action, "attendre");
});

test("des passages illisibles ou sans date : jamais de lancement à l'aveugle, jamais de plantage", () => {
  assert.equal(deciderStations({ passages: null, maintenant: A(25) }).action, "rien");
  assert.equal(deciderStations({ passages: undefined, maintenant: A(25) }).action, "rien");
  assert.equal(deciderStations({ passages: [{ status: "completed", created_at: "pas une date" }, { status: "completed" }], maintenant: A(25) }).action, "lancer");
});

// Un tour entier, vent.yml et stations.yml, avec de faux serveurs.
function fauxServeursDeux({ ventPrets = true, passagesVent = [], passagesStations = [], statutVent = 204, statutStations = 204, ventListe = 200, stationsListe = 200, avecStations = true }) {
  const appels = [];
  const repondre = (corps, status = 200) => new Response(JSON.stringify(corps), { status, headers: { "Content-Type": "application/json" } });
  const index = { run: ventPrets ? "2026-11-22T06:00Z" : "2026-11-22T00:00Z", layers: { dust: { run: "2026-11-22T00:00Z" }, uv: { run: "2026-11-22T00:00Z" } } };
  globalThis.fetch = async (url, options = {}) => {
    url = String(url);
    appels.push({ url, options });
    if (url.endsWith("/modele_essai/latest.json")) return repondre(icon("2026-11-22T06:00:00Z"));
    if (url.endsWith("/cams_essai/latest.json")) return repondre(CAMS);
    if (url.includes("/stations.yml/runs?")) return stationsListe !== 200 ? new Response("refus", { status: stationsListe }) : repondre({ workflow_runs: passagesStations });
    if (url.includes("/vent.yml/runs?")) return ventListe !== 200 ? new Response("refus", { status: ventListe }) : repondre({ workflow_runs: passagesVent });
    if (url.endsWith("/vent.yml/dispatches")) return new Response(null, { status: statutVent });
    if (url.endsWith("/stations.yml/dispatches")) return new Response(null, { status: statutStations });
    throw new Error(`adresse inattendue : ${url}`);
  };
  const env = {
    SOURCE: "https://source.test/data_spatial", MODELE: "modele_essai", MODELE_CAMS: "cams_essai", GITHUB_API: "https://github.test", BRANCHE: "main", WORKFLOW: "vent.yml",
    GITHUB_TOKEN: "jeton-de-test", DEPOT: "proprietaire/depot", INDEX: { fetch: async () => repondre(index) },
  };
  if (avecStations) env.WORKFLOW_STATIONS = "stations.yml";
  const lances = () => appels.filter((a) => a.url.endsWith("/dispatches")).map((a) => a.url.split("/workflows/")[1]);
  return { appels, env, lances };
}

test("dans la fenêtre, un tour lance stations.yml avec la branche et le jeton, sans entrée", async () => {
  const { appels, env, lances } = fauxServeursDeux({});
  const d = await tour(env, A(25));
  assert.equal(d.action, "rien"); // vent.yml est à jour
  assert.equal(d.stations.action, "lancer");
  assert.deepEqual(lances(), ["stations.yml/dispatches"]);
  const lancement = appels.find((a) => a.url.endsWith("/stations.yml/dispatches"));
  assert.equal(lancement.url, "https://github.test/repos/proprietaire/depot/actions/workflows/stations.yml/dispatches");
  assert.equal(lancement.options.headers.Authorization, "Bearer jeton-de-test");
  assert.deepEqual(JSON.parse(lancement.options.body), { ref: "main" });
});

test("hors fenêtre, aucune requête ne concerne stations.yml", async () => {
  const { appels, env, lances } = fauxServeursDeux({});
  const d = await tour(env, A(40));
  assert.equal(d.stations.action, "rien");
  assert.ok(!appels.some((a) => a.url.includes("stations.yml")));
  assert.deepEqual(lances(), []);
});

test("vent.yml et stations.yml se lancent chacun pour soi dans le même tour", async () => {
  const { env, lances } = fauxServeursDeux({ ventPrets: false });
  const d = await tour(env, A(25));
  assert.equal(d.action, "lancer");
  assert.equal(d.stations.action, "lancer");
  assert.deepEqual(lances().sort(), ["stations.yml/dispatches", "vent.yml/dispatches"]);
});

test("un passage de vent.yml en cours ne retient pas stations.yml, et inversement", async () => {
  const maintenant = A(25);
  // Commencé 3 minutes avant ce tour-ci (un passage vieux de plusieurs jours serait tenu pour perdu).
  const vent = { ...passage("Vent", 3, "in_progress", null), created_at: new Date(maintenant.getTime() - 3 * 60e3).toISOString() };
  let { env, lances } = fauxServeursDeux({ ventPrets: false, passagesVent: [vent] });
  assert.equal((await tour(env, maintenant)).action, "attendre");
  assert.deepEqual(lances(), ["stations.yml/dispatches"]);
  ({ env, lances } = fauxServeursDeux({ ventPrets: false, passagesStations: [passageStations(3, maintenant, "in_progress")] }));
  assert.equal((await tour(env, maintenant)).action, "lancer");
  assert.deepEqual(lances(), ["vent.yml/dispatches"]);
});

test("un passage de stations en cours ou récent (planification de GitHub comprise) : pas de lancement", async () => {
  const maintenant = A(25);
  for (const passagesStations of [[passageStations(3, maintenant, "in_progress", "schedule")], [passageStations(10, maintenant, "completed", "workflow_dispatch")]]) {
    const { env, lances } = fauxServeursDeux({ passagesStations });
    assert.equal((await tour(env, maintenant)).stations.action, "attendre");
    assert.deepEqual(lances(), []);
  }
});

test("la liste des passages de stations en erreur : vent.yml part quand même, aucun lancement de stations, l'erreur reste visible", async () => {
  const { env, lances } = fauxServeursDeux({ ventPrets: false, stationsListe: 500 });
  await assert.rejects(tour(env, A(25)), /liste des passages de stations : 500/);
  assert.deepEqual(lances(), ["vent.yml/dispatches"]);
});

test("la liste des passages de vent en erreur : stations.yml part quand même, l'erreur de vent reste visible", async () => {
  const { env, lances } = fauxServeursDeux({ ventListe: 403 });
  await assert.rejects(tour(env, A(25)), /liste des passages : 403/);
  assert.deepEqual(lances(), ["stations.yml/dispatches"]);
});

test("un lancement de stations refusé par GitHub est une erreur, et vent.yml est parti avant", async () => {
  const { env, lances } = fauxServeursDeux({ ventPrets: false, statutStations: 403 });
  await assert.rejects(tour(env, A(25)), /lancement de stations.yml refusé par GitHub : 403/);
  assert.deepEqual(lances().sort(), ["stations.yml/dispatches", "vent.yml/dispatches"]);
});

test("un lancement de vent refusé ne retient pas stations.yml", async () => {
  const { env, lances } = fauxServeursDeux({ ventPrets: false, statutVent: 403 });
  await assert.rejects(tour(env, A(25)), /lancement de vent.yml refusé par GitHub : 403/);
  assert.ok(lances().includes("stations.yml/dispatches"));
});

test("sans WORKFLOW_STATIONS, le minuteur ne touche pas aux stations", async () => {
  const { appels, env } = fauxServeursDeux({ avecStations: false });
  const d = await tour(env, A(25));
  assert.equal(d.stations, null);
  assert.ok(!appels.some((a) => a.url.includes("stations.yml")));
});

// --- satellite.yml : lancé aussi par le minuteur, par ses propres décisions -------------------------------------------------------------

import { ATTENTE_SAUTE_MINUTES, CADENCE_SATELLITE_MINUTES, ECART_SATELLITE_MINUTES, FENETRE_SATELLITE, deciderSatellite } from "../src/minuteur.js";

const S = (minute, heure = 13) => new Date(Date.UTC(2026, 11, 2, heure, minute));
const passageSatellite = (minutes, maintenant, status = "completed", event = "workflow_dispatch") => ({
  status, event, conclusion: status === "completed" ? "success" : null, created_at: new Date(maintenant.getTime() - minutes * 60e3).toISOString(),
});

test("satellite : sans passage récent, le tour lance un passage (qui attendra l'image lui-même)", () => {
  assert.equal(deciderSatellite({ passages: [], maintenant: S(0) }).action, "lancer");
  assert.equal(deciderSatellite({ passages: [passageSatellite(10, S(20))], maintenant: S(20) }).action, "lancer");
});

test("satellite : jamais de second lancement si un passage attend ou tourne, quel que soit son déclencheur", () => {
  for (const status of ["queued", "in_progress", "waiting", "requested", "pending"]) {
    for (const event of ["workflow_dispatch", "schedule"]) {
      const d = deciderSatellite({ passages: [passageSatellite(PERDU_EN_FILE_MINUTES - 1, S(20), status, event)], maintenant: S(20) });
      assert.equal(d.action, "attendre", `${status} ${event}`);
    }
  }
});

test(`satellite : le tour de :x5 ne double pas celui de :x0 (${ECART_SATELLITE_MINUTES} minutes au moins entre deux lancements)`, () => {
  assert.equal(deciderSatellite({ passages: [passageSatellite(5, S(5))], maintenant: S(5) }).action, "attendre");
  assert.equal(deciderSatellite({ passages: [passageSatellite(ECART_SATELLITE_MINUTES - 1, S(5))], maintenant: S(5) }).action, "attendre");
  assert.equal(deciderSatellite({ passages: [passageSatellite(ECART_SATELLITE_MINUTES, S(5))], maintenant: S(5) }).action, "lancer");
  // Le tour de :x0 a échoué (rien de lancé) : celui de :x5 rattrape.
  assert.equal(deciderSatellite({ passages: [passageSatellite(15, S(5))], maintenant: S(5) }).action, "lancer");
});

test("satellite : une image toutes les 20 minutes, lancement seulement aux tours de H + 20 et H + 25 (quand l'image doit être là)", () => {
  assert.equal(CADENCE_SATELLITE_MINUTES, 20);
  assert.deepEqual(FENETRE_SATELLITE, [20, 29]);
  const lances = [];
  for (let minute = 0; minute < 60; minute += 5) {
    if (deciderSatellite({ passages: [], maintenant: S(minute) }).action === "lancer") lances.push(minute);
  }
  // :00, :20, :40 = H + 20 des images de :40, :00, :20 ; :05, :25, :45 = H + 25, rattrapage d'un tour sans lancement.
  assert.deepEqual(lances, [0, 5, 20, 25, 40, 45]);
  const hors = deciderSatellite({ passages: [], maintenant: S(10) });
  assert.equal(hors.action, "rien");
  assert.match(hors.raison, /hors de la fenêtre de parution/);
  // Le tour de H + 25 ne double pas celui de H + 20 ; une minute hors des tours du cron suit la même règle.
  assert.equal(deciderSatellite({ passages: [passageSatellite(5, S(25))], maintenant: S(25) }).action, "attendre");
  assert.equal(deciderSatellite({ passages: [], maintenant: S(29) }).action, "lancer");
  assert.equal(deciderSatellite({ passages: [], maintenant: S(30) }).action, "rien");
  assert.equal(deciderSatellite({ passages: [], maintenant: S(19) }).action, "rien");
  // Au passage de l'heure (image de :40 lancée à :00 de l'heure suivante).
  assert.equal(deciderSatellite({ passages: [passageSatellite(20, S(0, 14))], maintenant: S(0, 14) }).action, "lancer");
});

test("satellite : passages illisibles, jamais de lancement à l'aveugle ; passages mal datés, pas de plantage", () => {
  assert.equal(deciderSatellite({ passages: null, maintenant: S(0) }).action, "rien");
  assert.equal(deciderSatellite({ passages: [{ status: "completed", created_at: "pas une date" }, { status: "completed" }], maintenant: S(0) }).action, "lancer");
});

function fauxServeursSatellite({ passagesSatellite = [], satelliteListe = 200, statutSatellite = 204, ventListe = 200 }) {
  const appels = [];
  const repondre = (corps, status = 200) => new Response(JSON.stringify(corps), { status, headers: { "Content-Type": "application/json" } });
  const index = { run: "2026-11-22T06:00Z", layers: { dust: { run: "2026-11-22T00:00Z" }, uv: { run: "2026-11-22T00:00Z" } } };
  globalThis.fetch = async (url, options = {}) => {
    url = String(url);
    appels.push({ url, options });
    if (url.endsWith("/modele_essai/latest.json")) return repondre(icon("2026-11-22T06:00:00Z"));
    if (url.endsWith("/cams_essai/latest.json")) return repondre(CAMS);
    if (url.includes("/satellite.yml/runs?")) return satelliteListe !== 200 ? new Response("refus", { status: satelliteListe }) : repondre({ workflow_runs: passagesSatellite });
    if (url.includes("/vent.yml/runs?")) return ventListe !== 200 ? new Response("refus", { status: ventListe }) : repondre({ workflow_runs: [] });
    if (url.endsWith("/satellite.yml/dispatches")) return new Response(null, { status: statutSatellite });
    throw new Error(`adresse inattendue : ${url}`);
  };
  const env = {
    SOURCE: "https://source.test/data_spatial", MODELE: "modele_essai", MODELE_CAMS: "cams_essai", GITHUB_API: "https://github.test", BRANCHE: "main", WORKFLOW: "vent.yml",
    WORKFLOW_SATELLITE: "satellite.yml", GITHUB_TOKEN: "jeton-de-test", DEPOT: "proprietaire/depot", INDEX: { fetch: async () => repondre(index) },
  };
  const lances = () => appels.filter((a) => a.url.endsWith("/dispatches")).map((a) => a.url.split("/workflows/")[1]);
  return { appels, env, lances };
}

test("satellite : un tour lance satellite.yml sans entrée, avec la branche et le jeton, et ne lit que cinq passages", async () => {
  const { appels, env, lances } = fauxServeursSatellite({});
  const d = await tour(env, S(0));
  assert.equal(d.satellite.action, "lancer");
  assert.deepEqual(lances(), ["satellite.yml/dispatches"]);
  const lancement = appels.find((a) => a.url.endsWith("/satellite.yml/dispatches"));
  assert.equal(lancement.options.headers.Authorization, "Bearer jeton-de-test");
  assert.deepEqual(JSON.parse(lancement.options.body), { ref: "main" });
  assert.ok(appels.some((a) => a.url.endsWith("/satellite.yml/runs?per_page=5")));
});

test("satellite : un passage en cours ne lance rien ; la liste en erreur n'empêche pas vent.yml et reste visible", async () => {
  let { env, lances } = fauxServeursSatellite({ passagesSatellite: [passageSatellite(3, S(20), "in_progress")] });
  assert.equal((await tour(env, S(20))).satellite.action, "attendre");
  assert.deepEqual(lances(), []);
  ({ env, lances } = fauxServeursSatellite({ satelliteListe: 500 }));
  await assert.rejects(tour(env, S(0)), /liste des passages du satellite : 500/);
  assert.deepEqual(lances(), []);
});

test("satellite : la liste de vent.yml en erreur ne retient pas le satellite", async () => {
  const { env, lances } = fauxServeursSatellite({ ventListe: 403 });
  await assert.rejects(tour(env, S(0)), /liste des passages : 403/);
  assert.deepEqual(lances(), ["satellite.yml/dispatches"]);
});

test("satellite : sans WORKFLOW_SATELLITE, aucune requête ne le concerne", async () => {
  const { appels, env } = fauxServeursSatellite({});
  delete env.WORKFLOW_SATELLITE;
  assert.equal((await tour(env, S(0))).satellite, null);
  assert.ok(!appels.some((a) => a.url.includes("satellite.yml")));
});

test(`satellite : Cloudflare pas allumé (dernier passage sauté), un essai par ${ATTENTE_SAUTE_MINUTES} minutes seulement`, () => {
  const saute = (minutes) => ({ ...passageSatellite(minutes, S(0)), conclusion: "skipped" });
  assert.equal(deciderSatellite({ passages: [saute(10)], maintenant: S(0) }).action, "rien");
  assert.equal(deciderSatellite({ passages: [saute(ATTENTE_SAUTE_MINUTES - 1)], maintenant: S(0) }).action, "rien");
  assert.equal(deciderSatellite({ passages: [saute(ATTENTE_SAUTE_MINUTES + 1)], maintenant: S(0) }).action, "lancer");
  // Un passage réussi plus récent que le sauté : on relance normalement.
  assert.equal(deciderSatellite({ passages: [saute(30), passageSatellite(15, S(0))], maintenant: S(0) }).action, "lancer");
});

// --- modeles.yml : les modèles fins, une décision par modèle ----------------------------------------------------------------------------

import { FENETRE_MODELES_HEURES, MODELES, PAGE_MODELES, calculCible, deciderModele, titreModele } from "../src/minuteur.js";

const M = new Date("2026-12-03T10:00:00Z");
const latest = (ref, completed = true) => ({ completed, reference_time: ref });
const passageModele = (titre, minutes, status = "completed", conclusion = "success") => ({
  display_title: `Modèles, ${titre}`, status, conclusion, created_at: new Date(M.getTime() - minutes * 60e3).toISOString(),
});
const decide = (cle, extra) => deciderModele({ cle, modele: MODELES[cle], passages: [], maintenant: M, ...extra });

test("modèles : le titre d'un passage se lit, avec ou sans calcul", () => {
  assert.deepEqual(titreModele("Modèles, ifs 2026-12-03T00:00Z"), { cle: "ifs", calcul: "2026-12-03T00:00Z", reste: "" });
  assert.deepEqual(titreModele("Modèles, gfs 2026-12-03T00:00Z sans complément"), { cle: "gfs", calcul: "2026-12-03T00:00Z", reste: "sans complément" });
  assert.deepEqual(titreModele("Modèles, icon2i"), { cle: "icon2i", calcul: null, reste: "" });
  assert.equal(titreModele("Vent, icon 2026-12-03T00:00Z"), null);
  assert.equal(titreModele(undefined), null);
});

test("modèles : le calcul visé suit les calculs pris de chaque modèle", () => {
  assert.equal(calculCible(MODELES.ifs, latest("2026-12-03T00:00:00Z")), "2026-12-03T00:00Z");
  // Calcul en cours : celui d'avant.
  assert.equal(calculCible(MODELES.ifs, latest("2026-12-03T06:00:00Z", false)), "2026-12-03T00:00Z");
  // ICON-EU toutes les 3 h : un calcul de 3 h ramène au principal de 0 h, complet ou non.
  assert.equal(calculCible(MODELES.iconeu, latest("2026-12-03T03:00:00Z")), "2026-12-03T00:00Z");
  assert.equal(calculCible(MODELES.iconeu, latest("2026-12-03T06:00:00Z", false)), "2026-12-03T00:00Z");
  // ICON-2I : 0 et 12 h ; un calcul de 12 h en cours ramène à celui de 0 h.
  assert.equal(calculCible(MODELES.icon2i, latest("2026-12-03T12:00:00Z", false)), "2026-12-03T00:00Z");
  assert.equal(calculCible(MODELES.ifs, null), null);
  assert.equal(calculCible(MODELES.ifs, { completed: true, reference_time: "illisible" }), null);
});

test("modèles : un calcul complet jamais publié est lancé avec sa clé", () => {
  const d = decide("ifs", { latest: latest("2026-12-03T00:00:00Z") });
  assert.equal(d.action, "lancer");
  assert.equal(d.cle, "ifs 2026-12-03T00:00Z");
});

test("modèles : un passage réussi du même calcul (ou d'un plus récent) suffit", () => {
  assert.equal(decide("ifs", { latest: latest("2026-12-03T00:00:00Z"), passages: [passageModele("ifs 2026-12-03T00:00Z", 60)] }).action, "rien");
  assert.equal(decide("ifs", { latest: latest("2026-12-03T00:00:00Z"), passages: [passageModele("ifs 2026-12-03T06:00Z", 60)] }).action, "rien");
  // Le passage réussi d'un autre modèle ne compte pas.
  assert.equal(decide("ifs", { latest: latest("2026-12-03T00:00:00Z"), passages: [passageModele("gfs 2026-12-03T00:00Z", 60)] }).action, "lancer");
  // Un passage réussi d'un calcul plus ancien : le nouveau part.
  assert.equal(decide("ifs", { latest: latest("2026-12-03T06:00:00Z"), passages: [passageModele("ifs 2026-12-03T00:00Z", 60)] }).action, "lancer");
});

test("modèles : un passage en cours du modèle fait attendre, celui d'un autre modèle non", () => {
  for (const status of ["queued", "in_progress", "waiting", "requested", "pending"]) {
    assert.equal(decide("ifs", { latest: latest("2026-12-03T00:00:00Z"), passages: [passageModele("ifs 2026-12-02T18:00Z", 3, status, null)] }).action, "attendre");
  }
  // Lancé à la main, sans calcul dans le titre : compté aussi.
  assert.equal(decide("ifs", { latest: latest("2026-12-03T00:00:00Z"), passages: [passageModele("ifs", 3, "in_progress", null)] }).action, "attendre");
  assert.equal(decide("ifs", { latest: latest("2026-12-03T00:00:00Z"), passages: [passageModele("gfs 2026-12-03T00:00Z", 3, "in_progress", null)] }).action, "lancer");
});

test(`modèles : pas plus de ${MAX_ESSAIS} essais pour un même calcul, ${ATTENTE_MINUTES} minutes entre deux`, () => {
  const echec = (minutes) => passageModele("ifs 2026-12-03T00:00Z", minutes, "completed", "failure");
  assert.equal(decide("ifs", { latest: latest("2026-12-03T00:00:00Z"), passages: [echec(10)] }).action, "attendre");
  assert.equal(decide("ifs", { latest: latest("2026-12-03T00:00:00Z"), passages: [echec(ATTENTE_MINUTES + 1)] }).action, "lancer");
  assert.equal(decide("ifs", { latest: latest("2026-12-03T00:00:00Z"), passages: [echec(40), echec(100)] }).action, "abandon");
});

test("modèles : un calcul figé n'est pas lancé", () => {
  const d = decide("arpege", { latest: latest("2026-12-02T12:00:00Z") });
  assert.equal(d.action, "rien");
  assert.match(d.raison, /figé/);
  // ICON-2I : 27 heures.
  assert.equal(decide("icon2i", { latest: latest("2026-12-02T12:00:00Z") }).action, "lancer");
});

test("modèles : GFS sans complément au même calcul part sans lui, puis repart quand le complément est prêt", () => {
  let d = decide("gfs", { latest: latest("2026-12-03T00:00:00Z"), complement: latest("2026-12-02T18:00:00Z") });
  assert.equal(d.action, "lancer");
  assert.equal(d.cle, "gfs 2026-12-03T00:00Z sans complément");
  // Publié sans complément, complément toujours en retard : rien.
  const sans = passageModele("gfs 2026-12-03T00:00Z sans complément", 60);
  d = decide("gfs", { latest: latest("2026-12-03T00:00:00Z"), complement: latest("2026-12-03T00:00:00Z", false), passages: [sans] });
  assert.equal(d.action, "rien");
  // Le complément est prêt : le même calcul repart, en entier.
  d = decide("gfs", { latest: latest("2026-12-03T00:00:00Z"), complement: latest("2026-12-03T00:00:00Z"), passages: [sans] });
  assert.equal(d.action, "lancer");
  assert.equal(d.cle, "gfs 2026-12-03T00:00Z");
  // Publié en entier : rien, même si le complément est illisible.
  d = decide("gfs", { latest: latest("2026-12-03T00:00:00Z"), complement: null, passages: [passageModele("gfs 2026-12-03T00:00Z", 30)] });
  assert.equal(d.action, "rien");
});

test("modèles : Cloudflare pas allumé, un essai par heure ; passages illisibles, rien", () => {
  const saute = { ...passageModele("ifs 2026-12-03T00:00Z", 10), conclusion: "skipped" };
  assert.equal(decide("ifs", { latest: latest("2026-12-03T00:00:00Z"), passages: [saute] }).action, "rien");
  assert.equal(decide("ifs", { latest: latest("2026-12-03T00:00:00Z"), passages: null }).action, "rien");
  assert.equal(decide("ifs", { latest: null }).action, "rien");
  // Passages mal datés : ignorés, pas de plantage.
  assert.equal(decide("ifs", { latest: latest("2026-12-03T00:00:00Z"), passages: [{ display_title: "Modèles, ifs 2026-12-03T00:00Z", status: "completed" }] }).action, "lancer");
});

function fauxServeursModeles({ passages = [], liste = 200, refus = [], latests = {}, autres = false }) {
  const appels = [];
  const repondre = (corps, status = 200) => new Response(JSON.stringify(corps), { status, headers: { "Content-Type": "application/json" } });
  const indexVent = { run: "2026-12-03T00:00Z", layers: { dust: { run: "2026-12-03T00:00Z" }, uv: { run: "2026-12-03T00:00Z" } } };
  globalThis.fetch = async (url, options = {}) => {
    url = String(url);
    appels.push({ url, options });
    if (url.endsWith("/modele_essai/latest.json")) return repondre(icon("2026-12-03T06:00:00Z"));
    if (url.endsWith("/cams_essai/latest.json")) return repondre(icon("2026-12-03T00:00:00Z"));
    if (url.includes("/modeles.yml/runs?")) return liste !== 200 ? new Response("refus", { status: liste }) : repondre({ workflow_runs: passages });
    if (url.includes("/runs?")) return repondre({ workflow_runs: [] });
    if (url.endsWith("/modeles.yml/dispatches")) {
      const cle = JSON.parse(options.body).inputs.modele;
      return new Response(null, { status: refus.includes(cle) ? 403 : 204 });
    }
    if (url.endsWith("/dispatches")) return new Response(null, { status: 204 });
    const jeu = url.match(/data_spatial\/([^/]+)\/latest\.json$/);
    if (jeu) return latests[jeu[1]] ? repondre(latests[jeu[1]]) : new Response("absent", { status: 404 });
    throw new Error(`adresse inattendue : ${url}`);
  };
  const env = {
    SOURCE: "https://source.test/data_spatial", MODELE: "modele_essai", MODELE_CAMS: "cams_essai", GITHUB_API: "https://github.test", BRANCHE: "main", WORKFLOW: "vent.yml",
    WORKFLOW_MODELES: "modeles.yml", GITHUB_TOKEN: "jeton-de-test", DEPOT: "proprietaire/depot", INDEX: { fetch: async () => repondre(indexVent) },
  };
  if (autres) Object.assign(env, { WORKFLOW_STATIONS: "stations.yml", WORKFLOW_SATELLITE: "satellite.yml" });
  const lances = () => appels.filter((a) => a.url.endsWith("/modeles.yml/dispatches")).map((a) => JSON.parse(a.options.body).inputs);
  return { appels, env, lances };
}

const TOUS = { ecmwf_ifs: latest("2026-12-03T00:00:00Z"), ncep_gfs013: latest("2026-12-03T00:00:00Z"), ncep_gfs025: latest("2026-12-03T00:00:00Z"),
  meteofrance_arpege_europe: latest("2026-12-03T06:00:00Z"), dwd_icon_eu_native: latest("2026-12-03T03:00:00Z"), italia_meteo_arpae_icon_2i: latest("2026-12-03T00:00:00Z") };

test("modèles : un tour lance chaque modèle en retard avec son entrée, et lit 6 latest.json et une liste bornée", async () => {
  const { appels, env, lances } = fauxServeursModeles({ latests: TOUS, passages: [passageModele("arpege 2026-12-03T06:00Z", 20)] });
  const d = await tour(env, M);
  assert.equal(d.modeles.arpege.action, "rien");
  assert.deepEqual(lances().map((e) => `${e.modele} | ${e.calcul}`).sort(), [
    "gfs | gfs 2026-12-03T00:00Z", "icon2i | icon2i 2026-12-03T00:00Z", "iconeu | iconeu 2026-12-03T00:00Z", "ifs | ifs 2026-12-03T00:00Z"]);
  const liste = appels.find((a) => a.url.includes("/modeles.yml/runs?")).url;
  assert.ok(liste.includes(`per_page=${PAGE_MODELES}`));
  const depuis = new Date(M.getTime() - FENETRE_MODELES_HEURES * 3600e3).toISOString().slice(0, 19) + "Z";
  assert.ok(liste.endsWith(`created=${encodeURIComponent(`>=${depuis}`)}`), liste);
  assert.equal(appels.filter((a) => a.url.endsWith("/latest.json") && !/modele_essai|cams_essai/.test(a.url)).length, 6);
  const lancement = appels.find((a) => a.url.endsWith("/modeles.yml/dispatches"));
  assert.equal(lancement.options.headers.Authorization, "Bearer jeton-de-test");
  assert.equal(JSON.parse(lancement.options.body).ref, "main");
});

test("modèles : un refus de GitHub pour un modèle ne retient ni les autres modèles ni vent.yml, et reste visible", async () => {
  const { env, lances, appels } = fauxServeursModeles({ latests: TOUS, refus: ["ifs"] });
  await assert.rejects(tour(env, M), /lancement de modeles.yml refusé par GitHub : 403/);
  assert.equal(lances().length, 5);
  assert.ok(appels.some((a) => a.url.endsWith("/vent.yml/dispatches")));
});

test("modèles : la liste des passages en erreur n'empêche pas vent.yml, aucun modèle n'est lancé", async () => {
  const { env, lances, appels } = fauxServeursModeles({ latests: TOUS, liste: 500 });
  await assert.rejects(tour(env, M), /liste des passages des modèles : 500/);
  assert.deepEqual(lances(), []);
  assert.ok(appels.some((a) => a.url.endsWith("/vent.yml/dispatches")));
});

test("modèles : un latest.json illisible ne retient que son modèle", async () => {
  const { lances, env } = fauxServeursModeles({ latests: { ...TOUS, ecmwf_ifs: null } });
  const d = await tour(env, M);
  assert.equal(d.modeles.ifs.action, "rien");
  assert.ok(lances().some((e) => e.modele === "gfs"));
  assert.ok(!lances().some((e) => e.modele === "ifs"));
});

test("modèles : sans WORKFLOW_MODELES, aucune requête ne les concerne", async () => {
  const { appels, env } = fauxServeursModeles({ latests: TOUS });
  delete env.WORKFLOW_MODELES;
  assert.equal((await tour(env, M)).modeles, null);
  assert.ok(!appels.some((a) => a.url.includes("modeles.yml") || a.url.includes("ecmwf_ifs")));
});

test("un tour reste sous 50 sous-requêtes, avec vent, stations, satellite et les cinq modèles lancés ensemble", async () => {
  const { appels, env, lances } = fauxServeursModeles({ latests: TOUS, autres: true });
  const d = await tour(env, new Date("2026-12-03T10:20:00Z"));
  assert.equal(d.stations.action, "lancer");
  assert.equal(d.satellite.action, "lancer");
  assert.equal(lances().length, 5);
  // + 1 lecture de l'index par la liaison de service (pas un fetch global).
  assert.ok(appels.length + 1 <= 50, `${appels.length + 1} sous-requêtes`);
  console.log(`sous-requêtes d'un tour chargé : ${appels.length + 1}`);
});

// --- Passages fantômes de GitHub : un passage ne retient que le temps qu'un vrai passage peut attendre ou tourner -----------------

import { DUREE_MAX_MINUTES, PERDU_EN_FILE_MINUTES, passageEnCours } from "../src/minuteur.js";

const F = new Date("2026-12-08T14:20:00Z");
const depuis = (minutes, status, extra = {}) => ({ status, created_at: new Date(F.getTime() - minutes * 60e3).toISOString(), ...extra });

test(`un passage pas encore commencé retient ${PERDU_EN_FILE_MINUTES} minutes, puis il est tenu pour perdu, quel que soit le workflow`, () => {
  for (const status of ["queued", "waiting", "requested", "pending"]) {
    for (const [cle, duree] of Object.entries(DUREE_MAX_MINUTES)) {
      assert.ok(passageEnCours([depuis(PERDU_EN_FILE_MINUTES - 1, status)], F, duree), `${status} ${cle}`);
      assert.equal(passageEnCours([depuis(PERDU_EN_FILE_MINUTES, status)], F, duree), undefined, `${status} ${cle}`);
    }
  }
});

test("un passage commencé retient jusqu'à la durée la plus longue de son workflow, puis il est tenu pour perdu", () => {
  for (const [cle, duree] of Object.entries(DUREE_MAX_MINUTES)) {
    assert.ok(passageEnCours([depuis(duree - 1, "in_progress")], F, duree), cle);
    assert.equal(passageEnCours([depuis(duree, "in_progress")], F, duree), undefined, cle);
  }
});

test("un passage terminé ne retient pas ; un passage relancé compte depuis son dernier essai ; un départ illisible retient", () => {
  assert.equal(passageEnCours([depuis(1, "completed", { conclusion: "success" })], F, DUREE_MAX_MINUTES.satellite), undefined);
  // Relancé : created_at reste celui du premier essai, run_started_at est celui du dernier.
  const relance = depuis(600, "queued", { run_started_at: new Date(F.getTime() - 2 * 60e3).toISOString() });
  assert.equal(passageEnCours([relance], F, DUREE_MAX_MINUTES.satellite), relance);
  assert.ok(passageEnCours([{ status: "queued", created_at: "pas une date" }], F, DUREE_MAX_MINUTES.satellite));
  assert.ok(passageEnCours([{ status: "in_progress" }], F, DUREE_MAX_MINUTES.satellite));
  // Un fantôme devant un vrai passage ne le cache pas.
  const vrai = depuis(3, "in_progress");
  assert.equal(passageEnCours([depuis(300, "queued"), vrai], F, DUREE_MAX_MINUTES.satellite), vrai);
});

test("les deux fantômes du 7 décembre 2026 ne retiennent plus le satellite ni les stations", () => {
  // Lancés à 19 h 20 min 13 s UTC, restés "queued" sans aucun travail ; GitHub refusait de les annuler (409).
  const fantome = { status: "queued", conclusion: null, event: "workflow_dispatch", created_at: "2026-12-07T19:20:13Z", run_started_at: "2026-12-07T19:20:13Z" };
  const reussi = { status: "completed", conclusion: "success", event: "workflow_dispatch", created_at: "2026-12-07T19:00:13Z" };
  const satellite = (quand) => deciderSatellite({ passages: [fantome, reussi], maintenant: new Date(quand) }).action;
  const stations = (quand) => deciderStations({ passages: [fantome], maintenant: new Date(quand) }).action;
  // Moins de 30 minutes après : il peut encore être un vrai passage en file, le minuteur attend.
  assert.equal(satellite("2026-12-07T19:40:00Z"), "attendre");
  assert.equal(stations("2026-12-07T19:50:00Z"), "attendre");
  // Au-delà, et le lendemain : tenu pour perdu, le minuteur relance.
  assert.equal(satellite("2026-12-07T20:00:00Z"), "lancer");
  assert.equal(stations("2026-12-07T19:55:00Z"), "lancer");
  assert.equal(satellite("2026-12-08T14:20:00Z"), "lancer");
  assert.equal(stations("2026-12-08T14:25:00Z"), "lancer");
});

test("satellite : un tour relance satellite.yml derrière un fantôme", async () => {
  const fantome = { status: "queued", conclusion: null, event: "workflow_dispatch", created_at: "2026-12-07T19:20:13Z", run_started_at: "2026-12-07T19:20:13Z" };
  const { env, lances } = fauxServeursSatellite({ passagesSatellite: [fantome] });
  assert.equal((await tour(env, F)).satellite.action, "lancer");
  assert.deepEqual(lances(), ["satellite.yml/dispatches"]);
});

test("vent et modèles : un passage en file depuis longtemps ne retient plus, un passage commencé dans ses délais si", () => {
  const vent = (p) => decider({ icon: icon("2026-11-22T06:00:00Z"), cams: CAMS, index: index("2026-11-22T00:00Z"), passages: [p], maintenant: MAINTENANT }).action;
  assert.equal(vent(passage("Vent", PERDU_EN_FILE_MINUTES - 1, "queued", null)), "attendre");
  assert.equal(vent(passage("Vent", PERDU_EN_FILE_MINUTES, "queued", null)), "lancer");
  assert.equal(vent(passage("Vent", DUREE_MAX_MINUTES.vent - 1, "in_progress", null)), "attendre");
  assert.equal(vent(passage("Vent", DUREE_MAX_MINUTES.vent, "in_progress", null)), "lancer");
  const modele = (p) => decide("ifs", { latest: latest("2026-12-03T00:00:00Z"), passages: [p] }).action;
  assert.equal(modele(passageModele("ifs 2026-12-02T18:00Z", PERDU_EN_FILE_MINUTES - 1, "queued", null)), "attendre");
  assert.equal(modele(passageModele("ifs 2026-12-02T18:00Z", PERDU_EN_FILE_MINUTES, "queued", null)), "lancer");
  assert.equal(modele(passageModele("ifs 2026-12-02T18:00Z", DUREE_MAX_MINUTES.modeles - 1, "in_progress", null)), "attendre");
  assert.equal(modele(passageModele("ifs 2026-12-02T18:00Z", DUREE_MAX_MINUTES.modeles, "in_progress", null)), "lancer");
});
