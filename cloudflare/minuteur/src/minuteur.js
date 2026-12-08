// Minuteur de l'atelier de Mawsim : la logique (index.js n'est que l'entrée du Worker, qui ne peut exporter que ses
// gestionnaires). Un Worker de Cloudflare lancé toutes les cinq minutes par un cron.
//
// Il lit le latest.json d'ICON (et de CAMS) chez Open-Meteo, le compare au calcul publié (index.json, lu par une
// liaison de service vers le Worker de l'index, sans adresse publique), et lance vent.yml sur GitHub par
// workflow_dispatch quand un calcul complet n'est pas encore en ligne.
//
// Garde-fous :
//   - il ne lance rien si un passage de vent.yml est en attente ou en cours, le temps qu'un vrai passage peut l'être (au-delà,
//     c'est un fantôme de GitHub : voir PERDU_EN_FILE_MINUTES ; règle commune aux quatre workflows) ;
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
// Il lance enfin modeles.yml (les modèles fins : ECMWF IFS, GFS, ARPEGE Europe, ICON-EU, ICON-2I), une décision par modèle, séparée
// de celles de vent.yml, stations.yml et satellite.yml, et séparée d'un modèle à l'autre (deciderModele) : un calcul complet du
// modèle (son latest.json) plus récent que le dernier passage réussi de ce modèle est lancé, avec le modèle et la clé du calcul
// ("ifs 2026-12-03T00:00Z") en entrée. Le calcul publié se lit dans les titres des passages réussis (un passage ne réussit que si
// son manifeste et toutes ses familles sont en ligne), pas dans le manifeste : le Worker ne lit pas d'autre Worker par workers.dev
// (erreur 1042 de Cloudflare sans drapeau de compatibilité) et une liaison de service vers un Worker de modèle pas encore créé
// ferait échouer son propre envoi.
//
// Secrets du Worker (rangés par l'utilisateur, jamais dans le dépôt) : GITHUB_TOKEN (jeton limité au dépôt de
// l'atelier, droit Actions en lecture et écriture) et DEPOT ("propriétaire/nom" du dépôt).
// Variables (wrangler.toml) : SOURCE, MODELE (celui de vent.yml), MODELE_CAMS, GITHUB_API, BRANCHE, WORKFLOW, WORKFLOW_STATIONS
// (absente : les stations ne sont pas lancées), WORKFLOW_SATELLITE (absente : le satellite n'est pas lancé), WORKFLOW_MODELES
// (absente : les modèles fins ne sont pas lancés).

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
// Un passage que GitHub montre en attente ou en cours peut n'être qu'un fantôme : le 7 décembre 2026 à 19 h 20 UTC, un passage du
// satellite et un des stations, lancés à la même seconde, sont restés "queued" sans aucun travail, et GitHub refusait de les
// annuler (409 : terminés pour lui). Le minuteur les attendait sans fin : ni images du satellite ni relevés pendant 19 heures.
// Un passage ne retient donc les lancements que le temps qu'un vrai passage peut attendre ou tourner :
//   - pas encore commencé (queued, waiting, requested, pending) : PERDU_EN_FILE_MINUTES après son départ (la file de GitHub prend
//     d'ordinaire moins d'une minute) ;
//   - commencé (in_progress) : DUREE_MAX_MINUTES de son workflow, au-delà de laquelle GitHub l'a arrêté.
// Passé ce temps, il est tenu pour perdu. Si c'était un vrai passage, le groupe de concurrence de son workflow fait attendre celui
// que le minuteur lance : jamais deux passages ensemble.
export const PERDU_EN_FILE_MINUTES = 30;
// La durée la plus longue d'un passage commencé, par workflow : les timeout-minutes de ses travaux bout à bout (vent.yml : preparer,
// puis publier-cloudflare) et une marge pour la mise en route des machines (test_minuteur_workflow.py vérifie qu'elle les suit).
export const MARGE_DUREE_MINUTES = 15;
export const DUREE_MAX_MINUTES = {
  vent: 90 + 60 + MARGE_DUREE_MINUTES,
  stations: 45 + MARGE_DUREE_MINUTES,
  satellite: 25 + MARGE_DUREE_MINUTES,
  modeles: 90 + MARGE_DUREE_MINUTES,
};

/**
 * Le premier des [passages] qui retient les lancements : en attente ou en cours, et pas tenu pour perdu (voir
 * PERDU_EN_FILE_MINUTES) ; undefined sinon. [dureeMax] : la DUREE_MAX_MINUTES de son workflow. Le départ est run_started_at (le
 * dernier essai d'un passage relancé), sinon created_at ; un départ illisible retient : on ne lance pas un passage dont on ne sait
 * pas s'il doublerait un autre.
 */
export function passageEnCours(passages, maintenant, dureeMax) {
  return passages.find((p) => {
    if (!EN_COURS.has(p.status)) return false;
    const depart = Date.parse(p.run_started_at || p.created_at);
    if (Number.isNaN(depart)) return true;
    const limite = p.status === "in_progress" ? dureeMax : PERDU_EN_FILE_MINUTES;
    return maintenant.getTime() - depart < limite * 60e3;
  });
}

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
 * passages : les derniers passages de vent.yml (API de GitHub : status, conclusion, display_title, created_at, run_started_at).
 * maintenant : une Date.
 */
export function decider({ icon, cams, index, passages, maintenant }) {
  const enCours = passageEnCours(passages, maintenant, DUREE_MAX_MINUTES.vent);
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
  const enCours = passageEnCours(passages, maintenant, DUREE_MAX_MINUTES.stations);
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
  const enCours = passageEnCours(passages, maintenant, DUREE_MAX_MINUTES.satellite);
  if (enCours) return { action: "attendre", raison: "passage en attente ou en cours" };
  const limite = maintenant.getTime() - ECART_SATELLITE_MINUTES * 60e3;
  if (passages.some((p) => Date.parse(p.created_at) > limite)) {
    return { action: "attendre", raison: `un passage a commencé il y a moins de ${ECART_SATELLITE_MINUTES} min` };
  }
  return { action: "lancer", raison: "aucun passage en cours ni récent" };
}

// Les modèles fins, comme modeles.MODELS de l'atelier (test_minuteur_workflow.py vérifie que la table le suit) : le jeu
// d'Open-Meteo, les heures des calculs pris, l'âge (heures) au-delà duquel un calcul est figé (deux cycles plus le délai de
// parution), et pour GFS le jeu qui lui donne ses rafales et sa pression.
export const MODELES = {
  ifs: { jeu: "ecmwf_ifs", calculs: [0, 6, 12, 18], fige: 19 },
  gfs: { jeu: "ncep_gfs013", calculs: [0, 6, 12, 18], fige: 20, complement: "ncep_gfs025" },
  arpege: { jeu: "meteofrance_arpege_europe", calculs: [0, 6, 12, 18], fige: 17 },
  iconeu: { jeu: "dwd_icon_eu_native", calculs: [0, 6, 12, 18], fige: 18 },
  icon2i: { jeu: "italia_meteo_arpae_icon_2i", calculs: [0, 12], fige: 27 },
};
// Passages lus pour les modèles : ceux des FENETRE_MODELES_HEURES dernières heures (ICON-2I a 12 heures entre deux calculs, et
// un calcul figé ne doit pas être relancé toutes les 12 heures), PAGE_MODELES au plus (environ 18 passages par jour).
export const FENETRE_MODELES_HEURES = 30;
export const PAGE_MODELES = 40;
export const SANS_COMPLEMENT = "sans complément";
const TITRE_MODELE = /^Modèles, (\w+)(?: (\d{4}-\d\d-\d\dT\d\d:\d\dZ)(?: (.+))?)?$/;

/** Le titre d'un passage de modeles.yml : {cle, calcul, reste} ("Modèles, gfs 2026-12-03T00:00Z sans complément"), ou null. */
export function titreModele(titre) {
  const trouve = typeof titre === "string" ? TITRE_MODELE.exec(titre) : null;
  return trouve ? { cle: trouve[1], calcul: trouve[2] ?? null, reste: trouve[3] ?? "" } : null;
}

/**
 * Le calcul à publier d'un modèle d'après son latest.json : le dernier, s'il est complet et parmi les calculs pris ; sinon le
 * dernier calcul pris d'avant (un calcul d'ICON-EU qui n'est pas principal, ou un calcul en cours : celui d'avant est complet ;
 * prepare.py le vérifie lui-même dans son meta.json). null si latest.json est illisible.
 */
export function calculCible(modele, latest) {
  const ref = latest ? heure(latest.reference_time) : null;
  const moment = ref ? Date.parse(ref.replace("Z", ":00Z")) : NaN;
  if (Number.isNaN(moment)) return null;
  for (let recul = 0; recul <= 24; recul++) {
    if (recul === 0 && latest.completed !== true) continue;
    const t = new Date(moment - recul * 3600e3);
    if (t.getUTCMinutes() === 0 && modele.calculs.includes(t.getUTCHours())) return heure(t.toISOString());
  }
  return null;
}

/**
 * Ce qu'il faut faire pour un modèle fin, sans réseau. Rend {action: "rien" | "attendre" | "abandon" | "lancer", raison, cle?}.
 *
 * cle : la clé du modèle ("ifs") ; modele : son entrée de MODELES ; latest, complement : les latest.json de son jeu et de son
 * complément (ou null) ; passages : les derniers passages de modeles.yml, tous modèles confondus (null s'ils sont illisibles : pas
 * de lancement) ; maintenant : une Date.
 */
export function deciderModele({ cle, modele, latest, complement = null, passages, maintenant }) {
  if (!Array.isArray(passages)) return { action: "rien", raison: "passages illisibles : pas de lancement" };
  const miens = passages.map((p) => ({ ...p, titre: titreModele(p.display_title) }))
    .filter((p) => p.titre && p.titre.cle === cle && !Number.isNaN(Date.parse(p.created_at)))
    .sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at));
  if (miens[0] && miens[0].conclusion === "skipped" && maintenant.getTime() - Date.parse(miens[0].created_at) < ATTENTE_SAUTE_MINUTES * 60e3) {
    return { action: "rien", raison: `dernier passage sauté (Cloudflare pas allumé) : un essai par ${ATTENTE_SAUTE_MINUTES} min` };
  }
  const enCours = passageEnCours(miens, maintenant, DUREE_MAX_MINUTES.modeles);
  if (enCours) return { action: "attendre", raison: `passage en cours (${enCours.display_title})` };

  const cible = calculCible(modele, latest);
  if (!cible) return { action: "rien", raison: "latest.json illisible ou aucun calcul complet" };
  const age = maintenant.getTime() - Date.parse(cible.replace("Z", ":00Z"));
  if (age > modele.fige * 3600e3) return { action: "rien", raison: `calcul ${cible} figé (plus de ${modele.fige} h)` };

  // Ce qui est en ligne : le calcul des passages réussis ; "sans complément" (GFS publié sans son ciel, ses rafales prises au vent
  // moyen) ne vaut que pour la clé "sans complément" du même calcul.
  const reussis = miens.filter((p) => p.status === "completed" && p.conclusion === "success" && p.titre.calcul);
  const complet = reussis.filter((p) => !p.titre.reste).map((p) => p.titre.calcul).sort().pop() ?? null;
  let suite = "";
  if (modele.complement) {
    const calculComplement = complement && complement.completed === true ? heure(complement.reference_time) : null;
    if (!calculComplement || calculComplement < cible) suite = SANS_COMPLEMENT;
  }
  const cleCalcul = `${cle} ${cible}${suite ? ` ${suite}` : ""}`;
  if (complet !== null && complet >= cible) return { action: "rien", raison: `à jour (${cle} en ligne : ${complet})` };
  if (suite && reussis.some((p) => p.titre.calcul === cible && p.titre.reste === suite)) {
    return { action: "rien", raison: `${cle} ${cible} en ligne sans complément ; ${modele.complement} pas encore complet` };
  }
  const raison = `${cle} ${cible} complet${suite ? ` (${modele.complement} en retard)` : ""}, en ligne : ${complet ?? "rien"}`;
  const depuis = maintenant.getTime() - FENETRE_HEURES * 3600e3;
  const essais = miens.filter((p) => p.display_title === `Modèles, ${cleCalcul}` && Date.parse(p.created_at) >= depuis);
  if (essais.length >= MAX_ESSAIS) return { action: "abandon", raison: `${raison} ; déjà ${essais.length} essais, plus de relance`, cle: cleCalcul };
  if (essais.length && maintenant.getTime() - Date.parse(essais[0].created_at) < ATTENTE_MINUTES * 60e3) {
    return { action: "attendre", raison: `${raison} ; dernier essai il y a moins de ${ATTENTE_MINUTES} min`, cle: cleCalcul };
  }
  return { action: "lancer", raison, cle: cleCalcul };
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

async function tourModeles(env, maintenant) {
  const cles = Object.keys(MODELES);
  const jeux = [...new Set(cles.flatMap((cle) => [MODELES[cle].jeu, MODELES[cle].complement].filter(Boolean)))];
  const depuis = new Date(maintenant.getTime() - FENETRE_MODELES_HEURES * 3600e3).toISOString().slice(0, 19) + "Z";
  const adresse = `${env.GITHUB_API}/repos/${env.DEPOT}/actions/workflows/${env.WORKFLOW_MODELES}/runs`
    + `?per_page=${PAGE_MODELES}&created=${encodeURIComponent(`>=${depuis}`)}`;
  const [liste, ...latests] = await Promise.all([
    fetch(adresse, { headers: enTetesGithub(env) }).then((r) => lireJson(r, "liste des passages des modèles")),
    ...jeux.map((jeu) => lireOuNull(fetch(`${env.SOURCE}/${jeu}/latest.json`), `latest.json de ${jeu}`)),
  ]);
  const parJeu = Object.fromEntries(jeux.map((jeu, i) => [jeu, latests[i]]));
  const passages = liste.workflow_runs || [];
  const decisions = {};
  for (const cle of cles) {
    const modele = MODELES[cle];
    decisions[cle] = deciderModele({ cle, modele, latest: parJeu[modele.jeu], complement: modele.complement ? parJeu[modele.complement] : null,
      passages, maintenant });
    console.log(`modèle ${cle} : ${decisions[cle].action} : ${decisions[cle].raison}`);
  }
  // Chaque lancement pour soi : un refus de GitHub pour un modèle ne retient pas les autres.
  const lances = await Promise.allSettled(cles.filter((cle) => decisions[cle].action === "lancer").map(async (cle) => {
    await lancer(env, env.WORKFLOW_MODELES, { modele: cle, calcul: decisions[cle].cle });
    console.log(`${env.WORKFLOW_MODELES} lancé (${decisions[cle].cle})`);
  }));
  const erreur = lances.find((r) => r.status === "rejected");
  if (erreur) throw erreur.reason;
  return decisions;
}

/**
 * Un tour du minuteur : lit, décide, lance au besoin, pour vent.yml, stations.yml (si WORKFLOW_STATIONS est donnée) et
 * satellite.yml (si WORKFLOW_SATELLITE est donnée) et modeles.yml (si WORKFLOW_MODELES est donnée, une décision par modèle), chacun de
 * son côté : l'erreur de l'un ne retient pas les autres, et le tour relance la première à la fin pour qu'elle reste visible dans les
 * journaux (dans l'ordre vent, stations, satellite, modèles).
 * Rend la décision de vent.yml, avec celle des stations sous "stations", celle du satellite sous "satellite" et celles des modèles
 * sous "modeles" (par clé).
 */
export async function tour(env, maintenant = new Date()) {
  if (!env.GITHUB_TOKEN || !env.DEPOT) throw new Error("secrets GITHUB_TOKEN et DEPOT absents");
  const [vent, stations, satellite, modeles] = await Promise.allSettled([
    tourVent(env, maintenant),
    env.WORKFLOW_STATIONS ? tourStations(env, maintenant) : Promise.resolve(null),
    env.WORKFLOW_SATELLITE ? tourSatellite(env, maintenant) : Promise.resolve(null),
    env.WORKFLOW_MODELES ? tourModeles(env, maintenant) : Promise.resolve(null),
  ]);
  const erreurs = [vent, stations, satellite, modeles].filter((r) => r.status === "rejected").map((r) => r.reason);
  if (erreurs.length > 1) for (const erreur of erreurs.slice(1)) console.log(`erreur aussi : ${erreur.message}`);
  if (erreurs.length) throw erreurs[0];
  return { ...vent.value, stations: stations.value, satellite: satellite.value, modeles: modeles.value };
}
