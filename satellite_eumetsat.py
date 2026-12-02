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
l'étape. **Non essayé contre le vrai Data Store** (aucun compte en local) : essais sur des réponses enregistrées d'après le code
d'EUMDAC. Si la connexion échoue, l'image part sans pluie ; elle ne tombe jamais pour cela.
"""
import base64
import hashlib
import html.parser
import http.client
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
RESEAU = (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException, OSError)


class ErreurDataStore(Exception):
    """Une étape du Data Store a échoué (le message ne dit que l'étape et le code HTTP)."""


class RefusCompte(ErreurDataStore):
    """Le CAS refuse l'identifiant ou le mot de passe."""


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
    """Un jeton du Data Store pour le passage (gardé tant qu'il vaut). [http] remplace Http dans les essais."""

    def __init__(self, user, password, http=None, clock=time.time):
        self.user, self.password = user, password
        self.http = http or Http()
        self.clock = clock
        self._token, self._expires = None, 0.0

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        user, password = env.get("EUMETSAT_USERNAME", "").strip(), env.get("EUMETSAT_PASSWORD", "")
        return cls(user, password) if user and password else None

    def token(self):
        if self._token and self.clock() < self._expires - 600:
            return self._token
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
            self._token = tokens["access_token"]
            self._expires = self.clock() + int(tokens.get("expires_in", 3600))
        except (ValueError, KeyError, TypeError) as error:
            raise ErreurDataStore("connexion : réponse du jeton illisible") from error
        return self._token

    def download(self, collection, product, entry=None):
        """Les octets d'un produit (ou d'un fichier du produit) ; None si 404 (pas encore là). Un 401 refait la connexion une
        fois ; 429 et 5xx sont réessayés."""
        url = f"{DOWNLOAD}/collections/{urllib.parse.quote(collection, safe='')}/products/{urllib.parse.quote(product, safe='')}"
        if entry:
            url += "/entry?" + urllib.parse.urlencode({"name": entry})
        renewed = False
        for attempt in range(4):
            headers = {"Authorization": f"Bearer {self.token()}", "User-Agent": AGENT, "referer": "EUMDAC.LIB"}
            status, _, body, _ = self.http("GET", url, headers=headers)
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


def read_rain(moment, connexion, log=print):
    """La pluie H40B de l'image [moment] (satellite_pluie.Pluie), ou None : pas de compte, pas encore au Data Store, connexion
    ou fichier en échec. Jamais d'exception : l'image part alors sans pluie."""
    if connexion is None:
        log("  pluie : secrets EUMETSAT_USERNAME et EUMETSAT_PASSWORD absents, image sans pluie")
        return None
    name = pluie.file_name(moment)
    try:
        data = connexion.download(pluie.COLLECTION, name, entry=name)
    except RefusCompte as error:
        log(f"  pluie : {error} ; image sans pluie")
        return None
    except (ErreurDataStore, *RESEAU) as error:
        log(f"  pluie : Data Store en échec ({type(error).__name__} : {str(error)[:120]}), image sans pluie")
        return None
    if data is None:
        log(f"  pluie : {moment:%H:%M} pas encore au Data Store, image sans pluie")
        return None
    try:
        return pluie.decode(data)
    except pluie.PluieIllisible as error:
        log(f"  pluie : {error}, image sans pluie")
        return None
