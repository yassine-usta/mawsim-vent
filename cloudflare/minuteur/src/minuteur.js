// Minuteur de l'atelier de Mawsim : la logique (index.js n'est que l'entrée du Worker, qui ne peut exporter que ses
// gestionnaires). Un Worker de Cloudflare lancé toutes les cinq minutes par un cron.
//
// Il lit le latest.json d'ICON (et de CAMS) chez Open-Meteo, le compare au calcul publié (index.json, lu par une
// liaison de service vers le Worker de l'index, sans adresse publique), et lance vent.yml sur GitHub par
// workflow_dispatch quand un calcul complet n'est pas encore en ligne.
//
// Garde-fous :
//   - il ne lance rien si un passage de vent.yml est en attente ou en cours ;
//   - il ne lance pas plus de MAX_ESSAIS passages pour un même calcul (sur les dernières FENETRE_HEURES), succès
//     compris : un passage qui ne met pas le calcul en ligne n'est pas relancé en boucle ;
//   - il attend ATTENTE_MINUTES après un essai avant le suivant.
// Chaque passage qu'il lance porte dans son titre la clé du calcul ("icon 2026-11-22T06:00Z") : c'est ce qui permet de
// compter les essais sans rien stocker.
//
// Il lance aussi stations.yml (les relevés SYNOP du DWD), par ses propres décisions, séparées de celles de vent.yml : la
// planification de GitHub n'a jamais lancé ce workflow depuis son envoi, et les relevés vieillissaient. Il le lance dans les
// fenêtres où le DWD a publié (de :20 à :34 et de :50 à :04, en UTC), seulement si aucun passage n'est en attente ou en cours et
// qu'aucun n'a commencé depuis ECART_STATIONS_MINUTES, quel que soit son déclencheur (la planification de GitHub, gardée en
// secours, comprise) : les deux voies ne se doublent pas. Une erreur de l'un des deux ne retient pas l'autre.
//
// Il lance enfin satellite.yml (le satellite composé, une image de Meteosat toutes les 20 minutes, heures nominales :00, :20 et
// :40 ; décision du 3 décembre 2026 pour alléger la charge de GitHub Actions), par ses propres décisions : EUMETView publie
// l'image de l'heure nominale H entre H + 17 min 30 s et H + 24 min (le plus souvent vers H + 20) ; le minuteur ne lance un
// passage que quand elle doit être là, aux tours de H + 20 et H + 25 (minutes :00, :05, :20, :25, :40, :45 de l'heure UTC,
// FENETRE_SATELLITE), et le passage l'attend 4 minutes au plus (capacités relues toutes les 15 s dans le passage, pas ici : le
// Worker n'a que 10 ms de calcul par tour). Règle : dans la fenêtre, aucun passage en attente ou en cours, et aucun commencé
// depuis ECART_SATELLITE_MINUTES, quel que soit son déclencheur ; le tour de H + 25 ne relance donc que si celui de H + 20 n'a
// rien lancé. Une erreur de l'un des trois ne retient pas les autres.
//
// Secrets du Worker (rangés par l'utilisateur, jamais dans le dépôt) : GITHUB_TOKEN (jeton limité au dépôt de
// l'atelier, droit Actions en lecture et écriture) et DEPOT ("propriétaire/nom" du dépôt).
// Variables (wrangler.toml) : SOURCE, MODELE (celui de vent.yml), MODELE_CAMS, GITHUB_API, BRANCHE, WORKFLOW, WORKFLOW_STATIONS
// (absente : les stations ne sont pas lancées), WORKFLOW_SATELLITE (absente : le satellite n'est pas lancé).

export const MAX_ESSAIS = 2;
export const FENETRE_HEURES = 12;
export const ATTENTE_MINUTES = 30;
export const ECART_STATIONS_MINUTES = 25;
// Un passage du satellite dure de 1 à 8 minutes (attente de l'image, 4 minutes au plus, comprise) ; 8 minutes séparent deux
// lancements au moins : le tour de H + 25 ne double pas celui de H + 20.
export const ECART_SATELLITE_MINUTES = 8;
// Cadence du satellite et fenêtre de lancement, en minutes après l'heure nominale (bornes comprises) : les tours de H + 20 et
// H + 25 (le cron de cinq minutes tombe sur :00, :05, :20, :25, :40 et :45 pour H = :40, :00 et :20).
export const CADENCE_SATELLITE_MINUTES = 20;
export const FENETRE_SATELLITE = [20, 29];
export const ATTENTE_SAUTE_MINUTES = 60;
// Fenêtres des relevés, en minutes de l'heure UTC, bornes comprises : de :20 à :34 et de :50 à :04 (le DWD publie l'heure H de 2
// à 40 minutes après H ; le cron de cinq minutes tombe sur :20, :25, :30 et :50, :55, :00).
export const FENETRES_STATIONS = [[20, 34], [50, 4]];
const EN_COURS = new Set(["queued", "in_progress", "waiting", "requested", "pending"]);

/** "2026-11-22T06:00:00Z" ou "2026-11-22T06:00Z" -> "2026-11-22T06:00Z" (la forme de l'index). */
export function heure(texte) {
  if (typeof texte !== "string" || texte.length < 16) return null;
  return `${texte.slice(0, 16)}Z`;
}

function plusRecent(a, b) {
  // Les heures ont toutes la même forme : l'ordre des textes est celui du temps.
  return a !== null && (b === null || a > b);
}

/**
 * Ce qu'il faut faire, sans réseau. Rend {action: "rien" | "attendre" | "abandon" | "lancer", raison, cle?, forcer?}.
 *
 * icon, cams : les latest.json d'Open-Meteo (ou null s'ils sont illisibles).
 * index : l'index publié (ou null : premier passage, ou index injoignable).
 * passages : les derniers passages de vent.yml (API de GitHub : status, conclusion, display_title, created_at).
 * maintenant : une Date.
 */
export function decider({ icon, cams, index, passages, maintenant }) {
  const enCours = passages.find((p) => EN_COURS.has(p.status));
  if (enCours) return { action: "attendre", raison: `passage en cours (${enCours.display_title})` };

  let cible = null;
  const publie = index ? heure(index.run) : null;
  const calculIcon = icon && icon.completed === true ? heure(icon.reference_time) : null;
  if (plusRecent(calculIcon, publie)) {
    cible = { cle: `icon ${calculIcon}`, forcer: false, raison: `ICON ${calculIcon} complet, en ligne : ${publie ?? "rien"}` };
  } else if (index && cams && cams.completed === true) {
    // CAMS a son propre calcul (0 h et 12 h UTC). L'atelier le prend à chaque passage, mais le contrôle de vent.yml ne
    // regarde que ICON : un calcul de CAMS plus récent que celui de la poussière ou de l'UV publiés demande un passage forcé.
    const calculCams = heure(cams.reference_time);
    const couches = index.layers || {};
    const publies = ["dust", "uv"].map((cle) => (couches[cle] ? heure(couches[cle].run) : null));
    const plusVieux = publies.includes(null) ? null : publies.sort()[0];
    if (plusRecent(calculCams, plusVieux)) {
      cible = { cle: `cams ${calculCams}`, forcer: true, raison: `CAMS ${calculCams} complet, en ligne : ${plusVieux ?? "rien"}` };
    }
  }
  if (!cible) return { action: "rien", raison: `à jour (ICON en ligne : ${publie ?? "rien"})` };

  const depuis = maintenant.getTime() - FENETRE_HEURES * 3600e3;
  const essais = passages
    .filter((p) => typeof p.display_title === "string" && p.display_title.includes(cible.cle))
    .filter((p) => Date.parse(p.created_at) >= depuis)
    .sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at));
  if (essais.length >= MAX_ESSAIS) {
    return { action: "abandon", raison: `${cible.raison} ; déjà ${essais.length} essais, plus de relance`, cle: cible.cle };
  }
  if (essais.length && maintenant.getTime() - Date.parse(essais[0].created_at) < ATTENTE_MINUTES * 60e3) {
    return { action: "attendre", raison: `${cible.raison} ; dernier essai il y a moins de ${ATTENTE_MINUTES} min`, cle: cible.cle };
  }
  return { action: "lancer", raison: cible.raison, cle: cible.cle, forcer: cible.forcer };
}

/** Vrai si [maintenant] est dans une des fenêtres des stations (la deuxième passe minuit d'heure : de :50 à :04). */
export function dansFenetreStations(maintenant) {
  const minute = maintenant.getUTCMinutes();
  return FENETRES_STATIONS.some(([debut, fin]) => (debut <= fin ? minute >= debut && minute <= fin : minute >= debut || minute <= fin));
}

/**
 * Ce qu'il faut faire pour stations.yml, sans réseau. Rend {action: "rien" | "attendre" | "lancer", raison}.
 * passages : les derniers passages de stations.yml, quel que soit leur déclencheur (ou null s'ils sont illisibles : on ne lance pas
 * un passage dont on ne sait pas s'il doublerait un autre).
 */
export function deciderStations({ passages, maintenant }) {
  if (!dansFenetreStations(maintenant)) return { action: "rien", raison: "hors fenêtre (:20 à :34, :50 à :04)" };
  if (!Array.isArray(passages)) return { action: "rien", raison: "passages illisibles : pas de lancement" };
  const enCours = passages.find((p) => EN_COURS.has(p.status));
  if (enCours) return { action: "attendre", raison: "passage en attente ou en cours" };
  const limite = maintenant.getTime() - ECART_STATIONS_MINUTES * 60e3;
  const recent = passages.find((p) => Date.parse(p.created_at) > limite);
  if (recent) return { action: "attendre", raison: `un passage a commencé il y a moins de ${ECART_STATIONS_MINUTES} min` };
  return { action: "lancer", raison: "fenêtre ouverte, aucun passage récent" };
}

/**
 * Ce qu'il faut faire pour satellite.yml, sans réseau. Rend {action: "rien" | "attendre" | "lancer", raison}.
 * passages : les derniers passages de satellite.yml, quel que soit leur déclencheur (null s'ils sont illisibles : pas de lancement).
 */
export function deciderSatellite({ passages, maintenant }) {
  if (!Array.isArray(passages)) return { action: "rien", raison: "passages illisibles : pas de lancement" };
  // Cloudflare pas allumé (variable CLOUDFLARE_ACTIF du dépôt) : le passage est sauté par GitHub sans rien coûter, mais le
  // minuteur n'en relance qu'un par heure pour voir si c'est allumé, au lieu de 144 passages sautés par jour.
  const dernier = [...passages].filter((p) => !Number.isNaN(Date.parse(p.created_at)))
    .sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at))[0];
  if (dernier && dernier.conclusion === "skipped" && maintenant.getTime() - Date.parse(dernier.created_at) < ATTENTE_SAUTE_MINUTES * 60e3) {
    return { action: "rien", raison: `dernier passage sauté (Cloudflare pas allumé) : un essai par ${ATTENTE_SAUTE_MINUTES} min` };
  }
  // Minutes depuis la dernière heure nominale de la cadence, comptées depuis l'heure ronde : H + 20 tombe sur :00, :20 ou :40.
  const apres = CADENCE_SATELLITE_MINUTES + (maintenant.getUTCMinutes() % CADENCE_SATELLITE_MINUTES);
  if (apres < FENETRE_SATELLITE[0] || apres > FENETRE_SATELLITE[1]) {
    return { action: "rien", raison: `hors de la fenêtre de parution (H + ${FENETRE_SATELLITE[0]} à H + ${FENETRE_SATELLITE[1]} min)` };
  }
  const enCours = passages.find((p) => EN_COURS.has(p.status));
  if (enCours) return { action: "attendre", raison: "passage en attente ou en cours" };
  const limite = maintenant.getTime() - ECART_SATELLITE_MINUTES * 60e3;
  if (passages.some((p) => Date.parse(p.created_at) > limite)) {
    return { action: "attendre", raison: `un passage a commencé il y a moins de ${ECART_SATELLITE_MINUTES} min` };
  }
  return { action: "lancer", raison: "aucun passage en cours ni récent" };
}

async function lireJson(reponse, quoi) {
  if (!reponse.ok) throw new Error(`${quoi} : ${reponse.status}`);
  return reponse.json();
}

async function lireOuNull(promesse, quoi) {
  try {
    return await lireJson(await promesse, quoi);
  } catch (erreur) {
    console.log(`${quoi} illisible (${erreur.message})`);
    return null;
  }
}

function enTetesGithub(env) {
  return {
    Accept: "application/vnd.github+json",
    Authorization: `Bearer ${env.GITHUB_TOKEN}`,
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "mawsim-minuteur",
  };
}

async function lancer(env, fichier, entrees) {
  const reponse = await fetch(`${env.GITHUB_API}/repos/${env.DEPOT}/actions/workflows/${fichier}/dispatches`, {
    method: "POST",
    headers: { ...enTetesGithub(env), "Content-Type": "application/json" },
    body: JSON.stringify(entrees ? { ref: env.BRANCHE, inputs: entrees } : { ref: env.BRANCHE }),
  });
  if (!reponse.ok) throw new Error(`lancement de ${fichier} refusé par GitHub : ${reponse.status} ${await reponse.text()}`);
}

async function tourVent(env, maintenant) {
  const workflow = `${env.GITHUB_API}/repos/${env.DEPOT}/actions/workflows/${env.WORKFLOW}`;
  const [icon, cams, index, liste] = await Promise.all([
    lireOuNull(fetch(`${env.SOURCE}/${env.MODELE}/latest.json`), "latest.json d'ICON"),
    lireOuNull(fetch(`${env.SOURCE}/${env.MODELE_CAMS}/latest.json`), "latest.json de CAMS"),
    lireOuNull(env.INDEX.fetch("https://index/index.json"), "index publié"),
    // Les passages ne sont pas facultatifs : sans eux, on ne sait pas si un passage tourne déjà.
    fetch(`${workflow}/runs?per_page=30`, { headers: enTetesGithub(env) }).then((r) => lireJson(r, "liste des passages")),
  ]);
  const decision = decider({ icon, cams, index, passages: liste.workflow_runs || [], maintenant });
  console.log(`${decision.action} : ${decision.raison}`);
  if (decision.action !== "lancer") return decision;

  await lancer(env, env.WORKFLOW, { forcer: String(decision.forcer), calcul: decision.cle });
  console.log(`${env.WORKFLOW} lancé (${decision.cle}, forcer : ${decision.forcer})`);
  return decision;
}

async function tourStations(env, maintenant) {
  // Hors fenêtre, aucune requête : le cron de cinq minutes tombe huit fois sur douze hors des fenêtres.
  if (!dansFenetreStations(maintenant)) {
    const decision = deciderStations({ passages: [], maintenant });
    console.log(`stations : ${decision.action} : ${decision.raison}`);
    return decision;
  }
  const liste = await fetch(`${env.GITHUB_API}/repos/${env.DEPOT}/actions/workflows/${env.WORKFLOW_STATIONS}/runs?per_page=10`, { headers: enTetesGithub(env) })
    .then((r) => lireJson(r, "liste des passages de stations"));
  const decision = deciderStations({ passages: liste.workflow_runs || [], maintenant });
  console.log(`stations : ${decision.action} : ${decision.raison}`);
  if (decision.action !== "lancer") return decision;

  await lancer(env, env.WORKFLOW_STATIONS, null);
  console.log(`${env.WORKFLOW_STATIONS} lancé`);
  return decision;
}

async function tourSatellite(env, maintenant) {
  // Cinq passages suffisent (un toutes les 10 minutes) : la réponse reste petite, et le calcul du tour aussi.
  const liste = await fetch(`${env.GITHUB_API}/repos/${env.DEPOT}/actions/workflows/${env.WORKFLOW_SATELLITE}/runs?per_page=5`, { headers: enTetesGithub(env) })
    .then((r) => lireJson(r, "liste des passages du satellite"));
  const decision = deciderSatellite({ passages: liste.workflow_runs || [], maintenant });
  console.log(`satellite : ${decision.action} : ${decision.raison}`);
  if (decision.action !== "lancer") return decision;

  await lancer(env, env.WORKFLOW_SATELLITE, null);
  console.log(`${env.WORKFLOW_SATELLITE} lancé`);
  return decision;
}

/**
 * Un tour du minuteur : lit, décide, lance au besoin, pour vent.yml, stations.yml (si WORKFLOW_STATIONS est donnée) et
 * satellite.yml (si WORKFLOW_SATELLITE est donnée), chacun de son côté : l'erreur de l'un ne retient pas les autres, et le tour relance
 * la première à la fin pour qu'elle reste visible dans les journaux (dans l'ordre vent, stations, satellite).
 * Rend la décision de vent.yml, avec celle des stations sous "stations" et celle du satellite sous "satellite".
 */
export async function tour(env, maintenant = new Date()) {
  if (!env.GITHUB_TOKEN || !env.DEPOT) throw new Error("secrets GITHUB_TOKEN et DEPOT absents");
  const [vent, stations, satellite] = await Promise.allSettled([
    tourVent(env, maintenant),
    env.WORKFLOW_STATIONS ? tourStations(env, maintenant) : Promise.resolve(null),
    env.WORKFLOW_SATELLITE ? tourSatellite(env, maintenant) : Promise.resolve(null),
  ]);
  const erreurs = [vent, stations, satellite].filter((r) => r.status === "rejected").map((r) => r.reason);
  if (erreurs.length > 1) for (const erreur of erreurs.slice(1)) console.log(`erreur aussi : ${erreur.message}`);
  if (erreurs.length) throw erreurs[0];
  return { ...vent.value, stations: stations.value, satellite: satellite.value };
}
