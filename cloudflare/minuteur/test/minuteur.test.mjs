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
  test(`un passage de stations ${status} n'est jamais doublé, même vieux`, () => {
    const maintenant = A(25);
    const d = deciderStations({ passages: [passageStations(120, maintenant, status)], maintenant });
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
  let { env, lances } = fauxServeursDeux({ ventPrets: false, passagesVent: [{ ...passage("Vent", 3, "in_progress", null) }] });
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
      const d = deciderSatellite({ passages: [passageSatellite(30, S(20), status, event)], maintenant: S(20) });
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
