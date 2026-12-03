"""Envoi direct des fichiers statiques d'un Worker par l'API de Cloudflare, sans wrangler, pour le satellite.

Pourquoi pas wrangler (comme publier.py) : wrangler décrit le dossier qu'on lui donne, il faudrait donc avoir sur le disque
les 21 000 tuiles (1,8 Go) de chaque passage pour n'en ajouter que 375. L'API d'envoi direct
(https://developers.cloudflare.com/workers/static-assets/direct-upload/) ne demande que le manifeste de tous les fichiers
(chemin, empreinte, taille) et ne réclame que les empreintes qu'elle n'a pas : un passage n'envoie que ses fichiers neufs.
L'état des empreintes publiées (etat.json) est servi par le Worker lui-même et relu au passage suivant.

Les trois temps, comme wrangler 4.166.0 (cloudflare/package-lock.json) les fait (wrangler-dist/cli.js, syncAssets et
createWorkerUploadForm, lus le 2 décembre 2026) :
  1. POST /accounts/{compte}/workers/scripts/{nom}/assets-upload-session, {"manifest": {"/chemin": {"hash", "size"}}} ;
     réponse : un jeton d'envoi (jwt, valable une heure) et des paquets d'empreintes à envoyer ("buckets", vides si
     Cloudflare a déjà tout : le jeton est alors celui de fin) ;
  2. pour chaque paquet, POST /accounts/{compte}/workers/assets/upload?base64=true avec le jeton d'envoi, un formulaire
     multipart dont chaque champ porte le nom de l'empreinte et le contenu en base64 ; la dernière réponse (201) porte le
     jeton de fin. Si le jeton dit "wrangler_single_asset_uploads", chaque fichier part seul, brut, vers
     /workers/assets/upload/{empreinte} ;
  3. PUT /accounts/{compte}/workers/scripts/{nom}?excludeScript=true&bindings_inherit=strict, formulaire multipart avec la
     seule partie "metadata" : {"assets": {"jwt": jeton de fin, "config": {..., "_headers": texte}}, "compatibility_date": ...}.
     C'est l'absence de "main_module" dans "metadata" qui fait un Worker de fichiers statiques seuls ; excludeScript=true
     demande seulement que la réponse ne renvoie pas le code (paramètres pris tels quels de wrangler).
Empreinte d'un fichier : BLAKE3 du contenu en base64 suivi de l'extension sans point, 32 premiers caractères hexadécimaux
(createFileHasher de wrangler ; la page de Cloudflare donne SHA-256 en exemple, on garde celle de wrangler pour que les
deux outils voient les mêmes fichiers).

Rien de propre au compte n'est écrit ni affiché : les réponses de l'API ne sont jamais imprimées en entier (seulement le
code et le message des erreurs, adresses masquées).
"""
import base64
import email.utils
import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

API = "https://api.cloudflare.com/client/v4"
AGENT = "mawsim-atelier"
ESSAIS = 5
# Plafond d'appels de ce passage : l'API de Cloudflare en permet 1 200 par 5 minutes et par utilisateur, partagés avec
# vent.yml et les autres envois du compte (https://developers.cloudflare.com/fundamentals/api/reference/limits/).
PLAFOND_APPELS, FENETRE_APPELS = 500, 300.0
ENVOIS_SIMULTANES = 50  # comme wrangler en envoi un par un (EDGE_KV_UPLOAD_CONCURRENCY), sauf si le jeton en dit moins
ADRESSE = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
TYPES = {"png": "image/png", "json": "application/json", "txt": "text/plain; charset=utf-8"}


class ErreurCloudflare(Exception):
    pass


class RefusJeton(ErreurCloudflare):
    """Le jeton est refusé : inutile d'essayer un autre Worker."""


class Introuvable(ErreurCloudflare):
    """Cloudflare réclame un ancien fichier que le Worker en ligne ne sert plus : le passage retire ce chemin de l'état."""

    def __init__(self, worker, path):
        super().__init__(f"{worker} : {path} réclamé par Cloudflare, introuvable en ligne")
        self.worker, self.path = worker, path


def retry_after(headers, default):
    """Secondes d'attente d'après Retry-After (nombre de secondes ou date HTTP), en-têtes lus sans tenir compte de la casse ;
    [default] si absent ou illisible."""
    value = None
    for key, item in (headers or {}).items():
        if str(key).lower() == "retry-after":
            value = str(item).strip()
    if not value:
        return default
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
        return max(0.0, when.timestamp() - time.time())
    except (TypeError, ValueError, IndexError):
        return default


def empreinte(data, chemin):
    """L'empreinte de wrangler (voir en tête)."""
    import blake3

    extension = os.path.splitext(chemin)[1][1:]
    return blake3.blake3(base64.b64encode(data) + extension.encode()).hexdigest()[:32]


def content_type(chemin):
    return TYPES.get(os.path.splitext(chemin)[1][1:].lower(), "application/null")


def _jwt_claims(token):
    try:
        payload = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        return {}


def multipart(parts):
    """Corps multipart/form-data : [parts] = [(nom, nom de fichier ou None, type, octets)]."""
    boundary = "mawsim" + uuid.uuid4().hex
    body = bytearray()
    for name, filename, ctype, data in parts:
        body += f"--{boundary}\r\n".encode()
        disposition = f'form-data; name="{name}"' + (f'; filename="{filename}"' if filename else "")
        body += f"Content-Disposition: {disposition}\r\n".encode()
        if ctype:
            body += f"Content-Type: {ctype}\r\n".encode()
        body += b"\r\n" + data + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    return bytes(body), f"multipart/form-data; boundary={boundary}"


def _errors(text):
    """Code et message des erreurs d'une réponse de l'API, adresses masquées (jamais la réponse entière)."""
    try:
        errors = json.loads(text).get("errors") or []
        found = "; ".join(f"{e.get('code')}: {e.get('message')}" for e in errors if isinstance(e, dict))
    except (ValueError, AttributeError):
        found = ""
    return ADRESSE.sub("[adresse masquée]", found or "réponse illisible")[:300]


class Api:
    """Appels à l'API de Cloudflare. [ouvrir] remplace urllib dans les essais (requête -> (statut, octets))."""

    def __init__(self, jeton, compte, ouvrir=None, pause=time.sleep, clock=time.time):
        self.jeton, self.compte = jeton, compte
        self.ouvrir = ouvrir or self._urllib
        self.pause, self.clock = pause, clock
        self.appels = 0
        self._moments = []
        self._verrou = threading.Lock()

    @staticmethod
    def _urllib(methode, url, entetes, corps):
        """(statut, octets, en-têtes) ; statut 0 pour une erreur du réseau (réessayée comme un 5xx)."""
        request = urllib.request.Request(url, data=corps, method=methode, headers=entetes)
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                return response.status, response.read(), dict(response.headers)
        except urllib.error.HTTPError as error:
            return error.code, error.read(), dict(error.headers or {})
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException, OSError) as error:
            return 0, str(type(error).__name__).encode(), {}

    def _plafond(self):
        """Attend que le passage reste sous PLAFOND_APPELS par FENETRE_APPELS."""
        while True:
            with self._verrou:
                now = self.clock()
                self._moments = [m for m in self._moments if now - m < FENETRE_APPELS]
                if len(self._moments) < PLAFOND_APPELS:
                    self._moments.append(now)
                    return
                wait = FENETRE_APPELS - (now - self._moments[0]) + 0.1
            self.pause(wait)

    def appel(self, methode, chemin, corps=None, type_corps=None, jeton=None, requete=None, statut_aussi=False):
        """Le "result" de la réponse ; avec [statut_aussi], (statut HTTP, result)."""
        url = API + chemin + ("?" + urllib.parse.urlencode(requete) if requete else "")
        entetes = {"Authorization": f"Bearer {jeton or self.jeton}", "User-Agent": AGENT}
        if type_corps:
            entetes["Content-Type"] = type_corps
        for essai in range(ESSAIS):
            self._plafond()
            with self._verrou:
                self.appels += 1
            statut, octets, reponse = self.ouvrir(methode, url, entetes, corps)
            texte = octets.decode("utf-8", "replace") if octets else ""
            if statut in (401, 403) or (statut >= 400) and re.search(r'"code":\s*(10000|10001|9106|9109)\b', texte):
                raise RefusJeton(f"{methode} {chemin.split('/')[-1]} : {statut} {_errors(texte)}")
            if statut == 0 or statut == 429 or statut >= 500:
                if essai < ESSAIS - 1:
                    self.pause(min(retry_after(reponse, 2.0 * (essai + 1)), 60))
                    continue
            if statut >= 400:
                raise ErreurCloudflare(f"{methode} {chemin.split('/')[-1]} : {statut} {_errors(texte)}")
            try:
                donnees = json.loads(texte) if texte else {}
            except ValueError as error:
                raise ErreurCloudflare(f"{methode} : réponse illisible") from error
            if donnees.get("success") is False:
                raise ErreurCloudflare(f"{methode} {chemin.split('/')[-1]} : {_errors(texte)}")
            return (statut, donnees.get("result") or {}) if statut_aussi else donnees.get("result") or {}
        raise ErreurCloudflare(f"{methode} {chemin.split('/')[-1]} : {statut} après {ESSAIS} essais")


def publier_worker(api, nom, manifeste, contenu, en_tetes, date_compatibilite, nouveau=False):
    """Publie une version du Worker [nom] : [manifeste] = {"/chemin": (empreinte, taille)} (tous ses fichiers),
    [contenu](chemin) rend les octets d'un fichier que Cloudflare réclame (fichier neuf, ou ancien qu'il aurait oublié).
    Rend {"envoyes": n, "octets": n, "appels": n}. [nouveau] : rend aussi l'adresse workers.dev active (premier envoi).
    Les deux temps (envoyer_fichiers, puis mettre_en_ligne) peuvent aussi se faire séparément : les modèles fins envoient
    les octets de tous les Workers d'une famille avant de les mettre en ligne à la suite (publier_modeles.py)."""
    appels = api.appels
    envoi = envoyer_fichiers(api, nom, manifeste, contenu)
    mettre_en_ligne(api, nom, envoi["jwt"], en_tetes, date_compatibilite, nouveau)
    return {"envoyes": envoi["envoyes"], "octets": envoi["octets"], "appels": api.appels - appels}


def mettre_en_ligne(api, nom, fin, en_tetes, date_compatibilite, nouveau=False):
    """Crée la version du Worker [nom] avec les fichiers d'un envoi fini ([fin] : son jeton de fin, valable une heure) : un
    PUT sans fichier, de quelques secondes. [nouveau] : active aussi l'adresse workers.dev (premier envoi)."""
    compte = urllib.parse.quote(api.compte)
    metadata = {"assets": {"jwt": fin, "config": {"_headers": en_tetes}}, "compatibility_date": date_compatibilite}
    corps, type_corps = multipart([("metadata", None, "application/json", json.dumps(metadata).encode())])
    api.appel("PUT", f"/accounts/{compte}/workers/scripts/{nom}", corps, type_corps,
              requete={"excludeScript": "true", "bindings_inherit": "strict"})
    if nouveau:
        api.appel("POST", f"/accounts/{compte}/workers/scripts/{nom}/subdomain",
                  json.dumps({"enabled": True, "previews_enabled": False}).encode(), "application/json")


def envoyer_fichiers(api, nom, manifeste, contenu, paquets_simultanes=1):
    """Les deux premiers temps : session d'envoi, puis les fichiers que Cloudflare n'a pas. Rien n'est encore en ligne. Rend
    {"jwt": jeton de fin, "envoyes": n, "octets": n}. [paquets_simultanes] : paquets envoyés à la fois (1 : l'un après
    l'autre, comme le satellite ; les modèles fins en envoient 3, comme wrangler) ; le jeton de fin est alors celui de la
    réponse 201 (Cloudflare la rend quand le dernier paquet est arrivé)."""
    compte = urllib.parse.quote(api.compte)
    session = api.appel("POST", f"/accounts/{compte}/workers/scripts/{nom}/assets-upload-session",
                        json.dumps({"manifest": {p: {"hash": h, "size": s} for p, (h, s) in manifeste.items()}}).encode(),
                        "application/json")
    jeton = session.get("jwt")
    paquets = session.get("buckets") or []
    par_empreinte, chemins = {}, {}
    for chemin, (h, _) in manifeste.items():
        par_empreinte.setdefault(h, chemin)
        chemins.setdefault(h, []).append(chemin)

    def octets_de(h):
        """Le contenu d'une empreinte : le premier de ses chemins qu'on peut lire (un fichier neuf du même contenu qu'un
        ancien oublié par Cloudflare suffit) ; Introuvable seulement si aucun ne l'est."""
        manque = None
        for chemin in chemins[h]:
            try:
                data = contenu(chemin)
            except Introuvable as error:
                manque = manque or error
                continue
            # Garde : jamais un fichier sous une autre empreinte que la sienne (Cloudflare ne la vérifie pas ; le 3 décembre
            # 2026, l'état du principal est parti sous l'empreinte de celui du fin).
            if empreinte(data, chemin) != h:
                raise ErreurCloudflare(f"{nom} : {chemin} : contenu différent de son empreinte, rien n'est envoyé")
            return data
        raise manque
    envoyes = octets = 0
    fin = jeton if not paquets else None
    seul = _jwt_claims(jeton or "").get("wrangler_single_asset_uploads") is True
    nb_paquets = len(paquets)
    if seul:
        # Cloudflare demande un fichier par requête : comme wrangler, plusieurs à la fois (le nombre que dit le jeton, 50 au
        # plus), sous le plafond d'appels de l'Api.
        hashes = [h for paquet in paquets for h in paquet]
        for h in hashes:
            if h not in par_empreinte:
                raise ErreurCloudflare(f"{nom} : Cloudflare réclame une empreinte absente du manifeste")
        datas = {h: octets_de(h) for h in hashes}  # Introuvable remonte avant tout envoi
        try:
            simultanes = int(_jwt_claims(jeton).get("edge_kv_upload_concurrency") or ENVOIS_SIMULTANES)
        except (TypeError, ValueError):
            simultanes = ENVOIS_SIMULTANES
        simultanes = max(1, min(simultanes, ENVOIS_SIMULTANES))

        def un(h):
            return api.appel("POST", f"/accounts/{compte}/workers/assets/upload/{h}", datas[h], content_type(par_empreinte[h]),
                             jeton=jeton).get("jwt")

        with ThreadPoolExecutor(simultanes) as pool:
            jetons = list(pool.map(un, hashes))
        fin = next((j for j in jetons if j), fin)
        envoyes, octets = len(hashes), sum(len(d) for d in datas.values())
        paquets = []
    for paquet in paquets:
        for h in paquet:
            if h not in par_empreinte:
                raise ErreurCloudflare(f"{nom} : Cloudflare réclame une empreinte absente du manifeste")

    def un_paquet(paquet, statut_aussi=True):
        """(statut, jeton rendu, fichiers, octets) d'un paquet : ses fichiers en base64 dans un formulaire multipart. Sans
        [statut_aussi] (un paquet après l'autre, l'appel d'avant), le statut est None."""
        parts, taille = [], 0
        for h in paquet:
            data = octets_de(h)
            parts.append((h, h, content_type(par_empreinte[h]), base64.b64encode(data)))
            taille += len(data)
        corps, type_corps = multipart(parts)
        if statut_aussi:
            statut, resultat = api.appel("POST", f"/accounts/{compte}/workers/assets/upload", corps, type_corps,
                                         jeton=jeton, requete={"base64": "true"}, statut_aussi=True)
        else:
            statut, resultat = None, api.appel("POST", f"/accounts/{compte}/workers/assets/upload", corps, type_corps,
                                               jeton=jeton, requete={"base64": "true"})
        return statut, resultat.get("jwt"), len(paquet), taille

    if paquets_simultanes > 1 and len(paquets) > 1:
        with ThreadPoolExecutor(min(paquets_simultanes, len(paquets))) as pool:
            rendus = list(pool.map(un_paquet, paquets))
        envoyes += sum(r[2] for r in rendus)
        octets += sum(r[3] for r in rendus)
        fin = next((r[1] for r in rendus if r[0] == 201 and r[1]), None) or next((r[1] for r in reversed(rendus) if r[1]), fin)
    else:
        for paquet in paquets:
            _, rendu, n, taille = un_paquet(paquet, statut_aussi=False)
            envoyes, octets = envoyes + n, octets + taille
            fin = rendu or fin
    if not fin:
        raise ErreurCloudflare(f"{nom} : envoi fini sans jeton de fin")
    return {"jwt": fin, "envoyes": envoyes, "octets": octets,
            "mode": "fichier par fichier" if seul else "par paquets", "paquets": nb_paquets}
