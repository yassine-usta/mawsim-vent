"""Connexion au Data Store d'EUMETSAT (version 2) et lecture de la pluie H40B, pour le satellite composé.

Connexion : le même échange que le client officiel EUMDAC 4.0.0 (src/eumdac/auth.py, token.py, endpoints.ini de l'étiquette
4.0.0, lus le 2 décembre 2026), codé avec la bibliothèque standard :
  1. GET https://user.eumetsat.int/cas/oidc/oidcAuthorize?response_type=code&client_id=api-public-auth-code
     &redirect_uri=https://api.eumetsat.int/cli&scope=openid profile email&state=...&code_challenge=...
     &code_challenge_method=S256&response_mode=fragment (redirections suivies, témoins gardés) : la page de connexion du CAS ;
  2. le premier formulaire de la page : son adresse et ses champs cachés, dont "execution" ;
  3. POST du formulaire (champs cachés, _eventId=submit, username, password), sans suivre les redirections ;
  4. les redirections suivies à la main (15 au plus) jusqu'à une adresse dont le fragment porte code= et state= (state vérifié) ;
  5. POST https://user.eumetsat.int/cas/oauth2.0/accessToken (grant_type=authorization_code, client_id, redirect_uri, code,
     code_verifier) : réponse JSON, access_token ;
  6. téléchargement avec "Authorization: Bearer <access_token>".
Identifiant et mot de passe : secrets GitHub EUMETSAT_USERNAME et EUMETSAT_PASSWORD (jamais dans le dépôt). La connexion v1
(clé et secret de consommateur) n'est pas employée : elle répond 401 après fin janvier 2027.

H40B (collection EO:EUM:DAT:1086) se lit sans recherche : le nom du produit suit l'heure
(satellite_pluie.file_name), et le fichier se prend dans le produit :
  GET https://api.eumetsat.int/data/download/2.0.0/collections/EO%3AEUM%3ADAT%3A1086/products/<nom>/entry?name=<nom>
404 : pas encore au Data Store.

Rien de ce que répond le Data Store n'est affiché (une réponse peut porter l'identifiant du compte) : seulement le code HTTP et
l'étape. Le jeton d'accès est masqué dans les journaux d'Actions dès qu'il est obtenu (::add-mask::) ; une redirection du
téléchargement vers un autre hôte est suivie sans l'en-tête Authorization (comme requests, qu'emploie EUMDAC ; urllib le
renverrait). Chaque connexion neuve part d'une boîte à témoins vide.

Jeton gardé (JetonGarde) : le jeton vaut 8 heures ; il est gardé d'un passage à l'autre dans le cache d'Actions, chiffré avec
une clé tirée du jeton d'API de Cloudflare (CLOUDFLARE_API_TOKEN), jamais du mot de passe : environ 3 connexions au CAS par
jour au lieu de 144. Illisible, d'un autre compte, expiré, refusé (401), ou jeton de Cloudflare changé : connexion neuve. Mot
de passe refusé par le CAS : Connexion.refus, plus aucun appel au CAS dans le passage ; satellite.py fait échouer le premier
passage refusé (un courriel de GitHub), note le refus dans etat.json et ne retente qu'au bout de 6 heures, sans échec (144
refus par jour pourraient faire verrouiller le compte). **Non essayé contre le vrai Data Store** (aucun compte en local) : essais sur des réponses enregistrées d'après le code
d'EUMDAC. Si la connexion échoue, l'image part sans pluie ; elle ne tombe jamais pour cela.
"""
import base64
import hashlib
import hmac
import html.parser
import http.cookiejar
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

import satellite_pluie as pluie

CAS_AUTHORIZE = "https://user.eumetsat.int/cas/oidc/oidcAuthorize"
CAS_TOKEN = "https://user.eumetsat.int/cas/oauth2.0/accessToken"
REDIRECT = "https://api.eumetsat.int/cli"
CLIENT_ID = "api-public-auth-code"
DOWNLOAD = "https://api.eumetsat.int/data/download/2.0.0"
# Celui d'EUMDAC 4.0.0 pour les pages du CAS ; pour le Data Store, un nom de client.
AGENT_CAS = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
AGENT = "mawsim-atelier (satellite)"
DELAI = 60


class ErreurDataStore(Exception):
    """Une étape du Data Store a échoué (le message ne dit que l'étape et le code HTTP)."""


class RefusCompte(ErreurDataStore):
    """Le CAS refuse l'identifiant ou le mot de passe."""


class _PasEncore:
    def __repr__(self):
        return "PAS_ENCORE"


PAS_ENCORE = _PasEncore()  # read_rain : le fichier n'est pas encore au Data Store (404), à redemander plus tard


def mask(secret):
    """Masque une valeur dans les journaux d'Actions (rien hors d'Actions : la commande l'afficherait)."""
    if secret and os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::add-mask::{secret}", flush=True)


class JetonGarde:
    """Le jeton d'accès gardé dans un fichier entre deux passages. Le cache d'Actions de la branche par défaut se lit depuis
    une demande de fusion : le fichier ne doit rien contenir d'exploitable sans un secret. Les clés sont donc tirées de
    [secret], le jeton d'API de Cloudflare (CLOUDFLARE_API_TOKEN, à forte entropie, déjà présent dans l'étape), par HMAC-SHA256
    avec un sel de 16 octets neuf à chaque écriture ; jamais du mot de passe EUMETSAT (le contrôle d'intégrité confirmerait
    chaque essai d'un mot de passe hors ligne). Chiffrement par flux HMAC-SHA256 en mode compteur, puis authentification
    HMAC-SHA256 de l'en-tête, du sel et du chiffré (chiffrer puis authentifier) : bibliothèque standard seule. Le compte EUMETSAT
    n'y figure que par une empreinte HMAC (un autre compte : jeton écarté). Un fichier illisible, modifié, d'un autre compte,
    ou écrit avec un autre jeton de Cloudflare (jeton changé) rend None : l'atelier se reconnecte au CAS."""

    ENTETE = b"MJ2"

    def __init__(self, path, secret, user):
        self.path = path
        self.secret = secret.encode() if isinstance(secret, str) else secret
        self.account = hmac.new(self.secret, b"mawsim-jeton-eumetsat/compte\0" + user.encode(), hashlib.sha256).hexdigest()[:32]

    def _keys(self, salt):
        derive = lambda label: hmac.new(self.secret, b"mawsim-jeton-eumetsat/" + label + b"\0" + salt, hashlib.sha256).digest()  # noqa: E731
        return derive(b"chiffrement"), derive(b"authentification")

    @staticmethod
    def _stream(key, size):
        return b"".join(hmac.new(key, i.to_bytes(8, "big"), hashlib.sha256).digest() for i in range((size + 31) // 32))[:size]

    def save(self, token, expires):
        salt = secrets.token_bytes(16)
        enc, mac = self._keys(salt)
        plain = json.dumps({"jeton": token, "expire": expires, "compte": self.account}).encode()
        cipher = bytes(a ^ b for a, b in zip(plain, self._stream(enc, len(plain))))
        tag = hmac.new(mac, self.ENTETE + salt + cipher, hashlib.sha256).digest()
        folder = os.path.dirname(self.path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(self.path, "wb") as out:
            out.write(self.ENTETE + salt + tag + cipher)

    def load(self):
        """(jeton, expiration en secondes depuis 1970) ou None."""
        try:
            with open(self.path, "rb") as source:
                data = source.read()
        except OSError:
            return None
        if not data.startswith(self.ENTETE) or len(data) < 3 + 16 + 32 + 2:
            return None
        salt, tag, cipher = data[3:19], data[19:51], data[51:]
        enc, mac = self._keys(salt)
        if not hmac.compare_digest(tag, hmac.new(mac, self.ENTETE + salt + cipher, hashlib.sha256).digest()):
            return None
        try:
            kept = json.loads(bytes(a ^ b for a, b in zip(cipher, self._stream(enc, len(cipher)))))
            if kept.get("compte") != self.account:
                return None
            return str(kept["jeton"]), float(kept["expire"])
        except (ValueError, KeyError, TypeError):
            return None


def pkce_s256(verifier):
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def build_auth_url(state=None, verifier=None):
    state = state or secrets.token_urlsafe(24)
    verifier = verifier or secrets.token_urlsafe(64)
    query = {"response_type": "code", "client_id": CLIENT_ID, "redirect_uri": REDIRECT, "scope": "openid profile email",
             "state": state, "code_challenge": pkce_s256(verifier), "code_challenge_method": "S256", "response_mode": "fragment"}
    return f"{CAS_AUTHORIZE}?{urllib.parse.urlencode(query)}", state, verifier


class _Form(html.parser.HTMLParser):
    """Le premier formulaire : son adresse et ses champs cachés (comme _LoginFormParser d'EUMDAC)."""

    def __init__(self):
        super().__init__()
        self.action, self.hidden, self._inside, self._found = None, {}, False, False

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag.lower() == "form" and not self._found:
            self._inside = self._found = True
            self.action = attributes.get("action")
        if tag.lower() == "input" and self._inside:
            if (attributes.get("type") or "").lower() == "hidden" and attributes.get("name"):
                self.hidden[attributes["name"]] = attributes.get("value") or ""


def parse_form(text, page_url):
    parser = _Form()
    parser.feed(text)
    parser.close()
    if not parser.hidden.get("execution"):
        found = re.search(r"""<input\b[^>]*\bname\s*=\s*["']execution["'][^>]*\bvalue\s*=\s*["']([^"']*)["']""", text, re.I)
        if not found:
            raise ErreurDataStore("connexion : pas de champ execution dans la page du CAS")
        parser.hidden["execution"] = html.unescape(found.group(1))
    return urllib.parse.urljoin(page_url, parser.action or "login"), parser.hidden


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Http:
    """Requêtes avec une boîte à témoins. Rend (statut, en-têtes en minuscules, octets, adresse finale)."""

    def __init__(self):
        jar = http.cookiejar.CookieJar()
        cookies = urllib.request.HTTPCookieProcessor(jar)
        self.follow = urllib.request.build_opener(cookies)
        self.stay = urllib.request.build_opener(cookies, _NoRedirect())

    def __call__(self, method, url, data=None, headers=None, follow=True):
        request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
        opener = self.follow if follow else self.stay
        try:
            with opener.open(request, timeout=DELAI) as response:
                return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read(), response.url
        except urllib.error.HTTPError as error:
            body = error.read() if error.fp else b""
            return error.code, {k.lower(): v for k, v in (error.headers or {}).items()}, body, url


class Connexion:
    """Un jeton du Data Store pour le passage (gardé tant qu'il vaut, et d'un passage à l'autre par [garde], JetonGarde).
    [http] remplace Http dans les essais ; [nouvelle_http] fabrique la Http de chaque connexion neuve (témoins vides). Après
    un refus du mot de passe (refus vrai), plus aucun appel au CAS dans ce passage."""

    def __init__(self, user, password, http=None, clock=time.time, garde=None, nouvelle_http=None):
        self.user, self.password = user, password
        self._new_http = nouvelle_http or ((lambda: http) if http is not None else Http)
        self.http = None
        self.clock = clock
        self.garde = garde
        self._token, self._expires = None, 0.0
        self._garde_lue = False
        self.refus = False  # le CAS a refusé l'identifiant ou le mot de passe dans ce passage
        self.renouvele = False  # un jeton neuf a été obtenu du CAS (à garder pour le passage suivant)
        self.connexions = 0  # connexions au CAS dans ce passage

    @classmethod
    def from_env(cls, env=None, jeton=None):
        """La connexion du compte des secrets, ou None sans eux. [jeton] : fichier du jeton gardé (cache d'Actions), chiffré
        avec CLOUDFLARE_API_TOKEN ; sans ce secret, le jeton n'est pas gardé (une connexion par passage)."""
        env = os.environ if env is None else env
        user, password = env.get("EUMETSAT_USERNAME", "").strip(), env.get("EUMETSAT_PASSWORD", "")
        if not (user and password):
            return None
        secret = env.get("CLOUDFLARE_API_TOKEN", "").strip()
        return cls(user, password, garde=JetonGarde(jeton, secret, user) if jeton and secret else None)

    def token(self):
        if self._token and self.clock() < self._expires - 600:
            return self._token
        if self.garde and not self._garde_lue:
            self._garde_lue = True
            kept = self.garde.load()
            if kept and self.clock() < kept[1] - 600:
                self._token, self._expires = kept
                mask(self._token)
                return self._token
        if self.refus:
            raise RefusCompte("connexion : identifiant ou mot de passe déjà refusé dans ce passage")
        self.connexions += 1
        self.http = self._new_http()  # boîte à témoins vide pour chaque connexion neuve
        auth_url, state, verifier = build_auth_url()
        status, _, body, final = self.http("GET", auth_url, headers={"User-Agent": AGENT_CAS})
        if status != 200:
            raise ErreurDataStore(f"connexion : page du CAS, HTTP {status}")
        action, hidden = parse_form(body.decode("utf-8", "replace"), final)
        form = {**hidden, "_eventId": "submit", "execution": hidden.get("execution", ""), "username": self.user,
                "password": self.password}
        data = urllib.parse.urlencode(form).encode()
        form_headers = {"User-Agent": AGENT_CAS, "Content-Type": "application/x-www-form-urlencoded"}
        status, headers, body, url = self.http("POST", action, data=data, headers=form_headers, follow=False)
        code = None
        for _ in range(15):
            if status not in (301, 302, 303, 307, 308) or not headers.get("location"):
                break
            location = urllib.parse.urljoin(url, headers["location"])
            fragment = urllib.parse.parse_qs(urllib.parse.urlparse(location).fragment)
            if fragment.get("code"):
                if fragment.get("state", [None])[0] != state:
                    raise ErreurDataStore("connexion : état OAuth inattendu")
                code = fragment["code"][0]
                break
            if status in (301, 302, 303):
                status, headers, body, url = self.http("GET", location, headers={"User-Agent": AGENT_CAS}, follow=False)
            else:
                status, headers, body, url = self.http("POST", location, data=data, headers=form_headers, follow=False)
        if code is None:
            text = (body or b"").decode("utf-8", "replace").lower()
            if "account is not recognised" in text or "invalid credentials" in text or status == 401:
                self.refus = True
                raise RefusCompte("connexion : identifiant ou mot de passe refusé par le CAS")
            raise ErreurDataStore(f"connexion : pas de code d'autorisation (HTTP {status})")
        exchange = urllib.parse.urlencode({"grant_type": "authorization_code", "client_id": CLIENT_ID, "redirect_uri": REDIRECT,
                                           "code": code, "code_verifier": verifier}).encode()
        status, headers, body, _ = self.http("POST", CAS_TOKEN, data=exchange,
                                             headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": AGENT})
        if status != 200:
            raise ErreurDataStore(f"connexion : échange du code, HTTP {status}")
        try:
            tokens = json.loads(body)
            self._token = str(tokens["access_token"])
            self._expires = self.clock() + int(tokens.get("expires_in", 3600))
        except (ValueError, KeyError, TypeError) as error:
            raise ErreurDataStore("connexion : réponse du jeton illisible") from error
        mask(self._token)
        self.renouvele = True
        if self.garde:
            try:
                self.garde.save(self._token, self._expires)
            except OSError:
                pass  # jeton pas gardé : connexion neuve au passage suivant
        return self._token

    def download(self, collection, product, entry=None):
        """Les octets d'un produit (ou d'un fichier du produit) ; None si 404 (pas encore là). Un 401 refait la connexion une
        fois ; 429 et 5xx sont réessayés."""
        url = f"{DOWNLOAD}/collections/{urllib.parse.quote(collection, safe='')}/products/{urllib.parse.quote(product, safe='')}"
        if entry:
            url += "/entry?" + urllib.parse.urlencode({"name": entry})
        renewed = False
        for attempt in range(4):
            status, body = self._get(url)
            if status == 200:
                return body
            if status == 404:
                return None
            if status == 401 and not renewed:
                self._token, renewed = None, True
                continue
            if status in (429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise ErreurDataStore(f"téléchargement : HTTP {status}")
        raise ErreurDataStore("téléchargement : trop d'essais")

    def _get(self, url, hops=5):
        """GET avec le jeton ; redirections suivies à la main, l'en-tête Authorization gardé seulement vers le même schéma et
        le même hôte (comme requests)."""
        token = self.token()
        if self.http is None:  # jeton repris de la garde : pas encore de connexion dans ce passage
            self.http = self._new_http()
        origin = urllib.parse.urlparse(url)[:2]
        for _ in range(hops + 1):
            headers = {"User-Agent": AGENT, "referer": "EUMDAC.LIB"}
            if urllib.parse.urlparse(url)[:2] == origin:
                headers["Authorization"] = f"Bearer {token}"
            status, response_headers, body, _ = self.http("GET", url, headers=headers, follow=False)
            if status in (301, 302, 303, 307, 308) and response_headers.get("location"):
                url = urllib.parse.urljoin(url, response_headers["location"])
                continue
            return status, body
        raise ErreurDataStore("téléchargement : trop de redirections")


def read_rain(moment, connexion, log=print, last=True, describe=None, quiet_missing=False):
    """La pluie H40B de l'image [moment] (satellite_pluie.Pluie), ou None : pas de compte, connexion ou fichier en échec,
    pluie illisible. Pas encore au Data Store (404) : PAS_ENCORE si [last] est faux (redemandée plus tard), None sinon.
    Jamais d'exception : l'image part alors sans pluie. D'une erreur imprévue, seul le type est journalisé (son message
    pourrait porter une réponse du Data Store). [describe] : appelé avec les octets du fichier téléchargé, avant le
    décodage (diagnostic de structure, satellite_pluie.describe). [quiet_missing] : un 404 rend None sans ligne au journal
    (rattrapage de la pluie, qui dit lui-même ce qu'il fait)."""
    if connexion is None:
        log("  pluie : secrets EUMETSAT_USERNAME et EUMETSAT_PASSWORD absents, image sans pluie")
        return None
    name = pluie.file_name(moment)
    try:
        data = connexion.download(pluie.COLLECTION, name, entry=name)
    except RefusCompte as error:
        log(f"  pluie : {error} ; image sans pluie")  # l'annonce et le code de sortie : satellite.note_connexion
        return None
    except ErreurDataStore as error:
        log(f"  pluie : Data Store en échec ({error}), image sans pluie")  # messages écrits ici : étape et code HTTP
        return None
    except Exception as error:  # noqa: BLE001 (réseau ou imprévu : le type seulement)
        log(f"  pluie : Data Store en échec ({type(error).__name__}), image sans pluie")
        return None
    if data is None:
        if quiet_missing:
            return None
        if not last:
            log(f"  pluie : {moment:%H:%M} pas encore au Data Store, redemandée après la lecture d'EUMETView")
            return PAS_ENCORE
        log(f"  pluie : {moment:%H:%M} toujours pas au Data Store, image sans pluie")
        return None
    if describe is not None:
        try:
            describe(data)
        except Exception as error:  # noqa: BLE001 (le diagnostic n'arrête jamais le passage)
            log(f"  diagnostic H40B en échec ({type(error).__name__})")
    try:
        return pluie.decode(data)
    except pluie.PluieIllisible as error:
        log(f"  pluie : {error}, image sans pluie")
        return None
    except Exception as error:  # noqa: BLE001
        log(f"  pluie : fichier illisible ({type(error).__name__}), image sans pluie")
        return None
