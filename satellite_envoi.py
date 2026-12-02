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
     seule partie "metadata" d'un Worker sans code : {"assets": {"jwt": jeton de fin, "config": {..., "_headers": texte}},
     "compatibility_date": ...}.
Empreinte d'un fichier : BLAKE3 du contenu en base64 suivi de l'extension sans point, 32 premiers caractères hexadécimaux
(createFileHasher de wrangler ; la page de Cloudflare donne SHA-256 en exemple, on garde celle de wrangler pour que les
deux outils voient les mêmes fichiers).

Rien de propre au compte n'est écrit ni affiché : les réponses de l'API ne sont jamais imprimées en entier (seulement le
code et le message des erreurs, adresses masquées).
"""
import base64
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

API = "https://api.cloudflare.com/client/v4"
AGENT = "mawsim-atelier"
ESSAIS = 5
ADRESSE = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
TYPES = {"png": "image/png", "json": "application/json", "txt": "text/plain; charset=utf-8"}


class ErreurCloudflare(Exception):
    pass


class RefusJeton(ErreurCloudflare):
    """Le jeton est refusé : inutile d'essayer un autre Worker."""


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

    def __init__(self, jeton, compte, ouvrir=None, pause=time.sleep):
        self.jeton, self.compte = jeton, compte
        self.ouvrir = ouvrir or self._urllib
        self.pause = pause
        self.appels = 0

    @staticmethod
    def _urllib(methode, url, entetes, corps):
        request = urllib.request.Request(url, data=corps, method=methode, headers=entetes)
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                return response.status, response.read(), dict(response.headers)
        except urllib.error.HTTPError as error:
            return error.code, error.read(), dict(error.headers or {})

    def appel(self, methode, chemin, corps=None, type_corps=None, jeton=None, requete=None):
        url = API + chemin + ("?" + urllib.parse.urlencode(requete) if requete else "")
        entetes = {"Authorization": f"Bearer {jeton or self.jeton}", "User-Agent": AGENT}
        if type_corps:
            entetes["Content-Type"] = type_corps
        for essai in range(ESSAIS):
            self.appels += 1
            statut, octets, reponse = self.ouvrir(methode, url, entetes, corps)
            texte = octets.decode("utf-8", "replace") if octets else ""
            if statut in (401, 403) or (statut >= 400) and re.search(r'"code":\s*(10000|10001|9106|9109)\b', texte):
                raise RefusJeton(f"{methode} {chemin.split('/')[-1]} : {statut} {_errors(texte)}")
            if statut == 429 or statut >= 500:
                attente = float((reponse or {}).get("Retry-After") or 0) or 2.0 * (essai + 1)
                if essai < ESSAIS - 1:
                    self.pause(min(attente, 60))
                    continue
            if statut >= 400:
                raise ErreurCloudflare(f"{methode} {chemin.split('/')[-1]} : {statut} {_errors(texte)}")
            try:
                donnees = json.loads(texte) if texte else {}
            except ValueError as error:
                raise ErreurCloudflare(f"{methode} : réponse illisible") from error
            if donnees.get("success") is False:
                raise ErreurCloudflare(f"{methode} {chemin.split('/')[-1]} : {_errors(texte)}")
            return donnees.get("result") or {}
        raise ErreurCloudflare(f"{methode} {chemin.split('/')[-1]} : {statut} après {ESSAIS} essais")


def publier_worker(api, nom, manifeste, contenu, en_tetes, date_compatibilite, nouveau=False):
    """Publie une version du Worker [nom] : [manifeste] = {"/chemin": (empreinte, taille)} (tous ses fichiers),
    [contenu](chemin) rend les octets d'un fichier que Cloudflare réclame (fichier neuf, ou ancien qu'il aurait oublié).
    Rend {"envoyes": n, "octets": n, "appels": n}. [nouveau] : rend aussi l'adresse workers.dev active (premier envoi)."""
    appels = api.appels
    compte = urllib.parse.quote(api.compte)
    session = api.appel("POST", f"/accounts/{compte}/workers/scripts/{nom}/assets-upload-session",
                        json.dumps({"manifest": {p: {"hash": h, "size": s} for p, (h, s) in manifeste.items()}}).encode(),
                        "application/json")
    jeton = session.get("jwt")
    paquets = session.get("buckets") or []
    par_empreinte = {}
    for chemin, (h, _) in manifeste.items():
        par_empreinte.setdefault(h, chemin)
    envoyes = octets = 0
    fin = jeton if not paquets else None
    seul = _jwt_claims(jeton or "").get("wrangler_single_asset_uploads") is True
    for paquet in paquets:
        if seul:
            for h in paquet:
                data = contenu(par_empreinte[h])
                resultat = api.appel("POST", f"/accounts/{compte}/workers/assets/upload/{h}", data,
                                     content_type(par_empreinte[h]), jeton=jeton)
                envoyes, octets = envoyes + 1, octets + len(data)
                fin = resultat.get("jwt") or fin
            continue
        parts = []
        for h in paquet:
            if h not in par_empreinte:
                raise ErreurCloudflare(f"{nom} : Cloudflare réclame une empreinte absente du manifeste")
            data = contenu(par_empreinte[h])
            parts.append((h, h, content_type(par_empreinte[h]), base64.b64encode(data)))
            envoyes, octets = envoyes + 1, octets + len(data)
        corps, type_corps = multipart(parts)
        resultat = api.appel("POST", f"/accounts/{compte}/workers/assets/upload", corps, type_corps, jeton=jeton,
                             requete={"base64": "true"})
        fin = resultat.get("jwt") or fin
    if not fin:
        raise ErreurCloudflare(f"{nom} : envoi fini sans jeton de fin")
    metadata = {"assets": {"jwt": fin, "config": {"_headers": en_tetes}}, "compatibility_date": date_compatibilite}
    corps, type_corps = multipart([("metadata", None, "application/json", json.dumps(metadata).encode())])
    api.appel("PUT", f"/accounts/{compte}/workers/scripts/{nom}", corps, type_corps,
              requete={"excludeScript": "true", "bindings_inherit": "strict"})
    if nouveau:
        api.appel("POST", f"/accounts/{compte}/workers/scripts/{nom}/subdomain",
                  json.dumps({"enabled": True, "previews_enabled": False}).encode(), "application/json")
    return {"envoyes": envoyes, "octets": octets, "appels": api.appels - appels}
