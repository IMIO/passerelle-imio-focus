import base64
import datetime
import hashlib
import json
import mimetypes
import re
import time
import urllib.parse
import uuid
from zoneinfo import ZoneInfo

import requests
from django.db import models
from django.utils import timezone
from passerelle.base.models import BaseResource, SkipJob
from passerelle.utils.api import endpoint
from passerelle.utils.jsonresponse import APIError
from passerelle.utils.http_authenticators import TokenAuth


_BRUSSELS_TZ = ZoneInfo("Europe/Brussels")

# Types MIME acceptés par attachmentHandler (enum du swagger) : tout autre
# fichier est refusé par Focus, on l'écarte donc avant de tenter l'envoi.
FOCUS_MIME_TYPES = frozenset(
    [
        "application/pdf",
        "image/bmp",
        "image/jpeg",
        "image/png",
        "application/msword",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.template",
        "application/vnd.ms-word.document.macroEnabled.12",
        "application/vnd.ms-word.template.macroEnabled.12",
        "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.template",
        "application/vnd.ms-excel.sheet.macroEnabled.12",
        "application/vnd.ms-excel.template.macroEnabled.12",
        "application/vnd.ms-excel.addin.macroEnabled.12",
        "application/vnd.ms-excel.sheet.binary.macroEnabled.12",
        "application/vnd.ms-powerpoint",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/vnd.openxmlformats-officedocument.presentationml.template",
        "application/vnd.openxmlformats-officedocument.presentationml.slideshow",
        "application/vnd.ms-powerpoint.addin.macroEnabled.12",
        "application/vnd.ms-powerpoint.presentation.macroEnabled.12",
        "application/vnd.ms-powerpoint.template.macroEnabled.12",
        "application/vnd.ms-powerpoint.slideshow.macroEnabled.12",
    ]
)


class TemporaryError(APIError):
    """Échec probablement passager (réseau, 5xx, 429) : une tâche de fond peut
    retenter plus tard, contrairement à un refus (4xx) qui se reproduirait."""


def _is_temporary_status(status_code):
    return status_code >= 500 or status_code == 429


def find_files(value, path=None, results=None):
    """Parcourt une demande w.c.s. (JSON) et renvoie [(chemin, fichier)] pour
    chaque fichier dont le contenu est inclus (clé content_is_base64). Le chemin
    (liste de clés/indices) permet de retrouver le fichier plus tard."""
    if path is None:
        path = []
    if results is None:
        results = []
    if isinstance(value, dict):
        if value.get("content_is_base64") and "content" in value:
            results.append((path, value))
        for key, item in value.items():
            find_files(item, path + [key], results)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            find_files(item, path + [index], results)
    return results


def get_at_path(value, path):
    for key in path:
        try:
            value = value[key]
        except (KeyError, IndexError, TypeError):
            return None
    return value


def file_sha256(file_obj):
    return hashlib.sha256(file_obj["content"].encode()).hexdigest()


def resolve_mime_type(content_type, filename):
    """Type MIME accepté par Focus, ou None. w.c.s. renvoie parfois
    application/octet-stream : on se rabat alors sur l'extension du fichier."""
    if content_type in FOCUS_MIME_TYPES:
        return content_type
    guessed, dummy = mimetypes.guess_type(filename or "")
    if guessed in FOCUS_MIME_TYPES:
        return guessed
    return None
# datetime ISO sans information de fuseau (ni 'Z' ni offset)
_NAIVE_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?(\.\d+)?$")


def _coerce_bool(value):
    """Booléen envoyé en chaîne par w.c.s. ("true"/"false") → booléen JSON."""
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes", "oui"):
            return True
        if lowered in ("false", "0", "no", "non", ""):
            return False
    return value


def _coerce_int(value):
    """Nombre envoyé en chaîne par w.c.s. ("500") → entier."""
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return value


def _json_body(response):
    """Corps JSON d'une réponse Focus, parfois double-encodé (une chaîne JSON)."""
    try:
        body = response.json()
    except ValueError:
        return response.text
    if isinstance(body, str):
        try:
            return json.loads(body)
        except ValueError:
            pass
    return body


def localize_brussels_datetimes(value):
    """Convertit récursivement les datetimes ISO « naïfs » (sans fuseau) du payload :
    ils sont interprétés comme heure locale Europe/Brussels (offset été/hiver géré
    automatiquement) puis convertis en UTC (suffixe Z). Les datetimes déjà munis
    d'un 'Z' ou d'un offset sont laissés intacts."""
    if isinstance(value, dict):
        return {k: localize_brussels_datetimes(v) for k, v in value.items()}
    if isinstance(value, list):
        return [localize_brussels_datetimes(v) for v in value]
    if isinstance(value, str) and _NAIVE_DATETIME_RE.match(value):
        try:
            dt = datetime.datetime.fromisoformat(value)
        except ValueError:
            return value
        dt = dt.replace(tzinfo=_BRUSSELS_TZ).astimezone(datetime.timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return value


def explode_activities(payload):
    """Transforme providerData.activities.activities, fournie par WCS sous forme
    de chaîne (une activité par ligne) ou de liste de chaînes, en la liste d'objets
    attendue par Focus : [{"description": "..."}]. Une liste d'objets déjà formée
    est laissée intacte."""
    if not isinstance(payload, dict):
        return payload
    provider_data = payload.get("providerData")
    activities = provider_data.get("activities") if isinstance(provider_data, dict) else None
    if not isinstance(activities, dict) or "activities" not in activities:
        return payload
    acts = activities["activities"]
    if isinstance(acts, str):
        # séparateur souple : saut de ligne ou « | » (les libellés peuvent contenir
        # des virgules, donc on n'utilise pas la virgule comme séparateur).
        items = [p.strip() for p in re.split(r"[\r\n|]+", acts) if p.strip()]
    elif isinstance(acts, list):
        items = acts
    else:
        return payload
    normalized = [
        {"description": a} if isinstance(a, str) else a
        for a in items
        if (a.strip() if isinstance(a, str) else a)
    ]
    if normalized:
        activities["activities"] = normalized
    else:
        activities.pop("activities", None)
    return payload


_CONTACT_ROLE_SOURCES = (
    ("_applicants", "applicant"),
    ("_contacts", "contact"),
    ("_onsite", "onSiteManager"),
)


def explode_contacts(payload):
    """Construit providerData.contact.contacts[] à partir de champs sources fournis
    par WCS (blocs répétables). Chaque source est une chaîne « prénom|nom », une
    personne par ligne :
      _applicants → type 'applicant', _contacts → 'contact', _onsite → 'onSiteManager'.
    Les infos d'organisation (_company / _association / _corporateNumber /
    _department) sont appliquées au premier contact 'applicant'. Les champs sources
    (préfixe « _ ») sont retirés du payload. Si aucune source n'est présente, le
    tableau contacts existant est laissé intact."""
    if not isinstance(payload, dict):
        return payload
    provider_data = payload.get("providerData")
    contact = provider_data.get("contact") if isinstance(provider_data, dict) else None
    if not isinstance(contact, dict):
        return payload

    built = []
    has_source = False
    for key, ctype in _CONTACT_ROLE_SOURCES:
        raw = contact.pop(key, None)
        if not isinstance(raw, str):
            continue
        has_source = True
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = [p.strip() for p in line.split("|")]
            person = {}
            if len(parts) > 0 and parts[0]:
                person["firstName"] = parts[0]
            if len(parts) > 1 and parts[1]:
                person["lastName"] = parts[1]
            if person:
                person["type"] = ctype
                built.append(person)

    # Infos d'organisation → appliquées à tous les contacts 'applicant'
    # (p. ex. plusieurs responsables légaux d'une même société).
    org = {
        "companyName": contact.pop("_company", None),
        "associationName": contact.pop("_association", None),
        "corporateNumber": contact.pop("_corporateNumber", None),
        "department": contact.pop("_department", None),
    }
    for person in built:
        if person.get("type") == "applicant":
            for field, value in org.items():
                if value:
                    person[field] = value

    if has_source:
        contact["contacts"] = built
    return payload


def purge_empty_values(value):
    """Supprime récursivement les clés / éléments dont la valeur est vide (chaîne
    vide ou None) ET les conteneurs (dict, list) devenus vides après nettoyage.
    Les gabarits WCS (default_if_none:"") produisent des "" pour les champs non
    remplis ; sans retirer aussi les conteneurs vides résultants, un objet comme
    `location.fixedLocation = {}` casserait les schémas anyOf de Focus
    (additionalProperties:false). Les booléens (False) et les nombres (0) sont
    conservés."""

    def is_empty(v):
        return v is None or v == "" or (isinstance(v, (dict, list)) and not v)

    if isinstance(value, dict):
        cleaned = {}
        for k, v in value.items():
            v = purge_empty_values(v)
            if not is_empty(v):
                cleaned[k] = v
        return cleaned
    if isinstance(value, list):
        cleaned = []
        for v in value:
            v = purge_empty_values(v)
            if not is_empty(v):
                cleaned.append(v)
        return cleaned
    return value


def normalize_unconfirmed_advices(body):
    """Ramène la réponse de advices/unconfirmed à une liste de références
    {external_id, advice_request_id, status}.

    Deux formats coexistent (constaté le 2026-11-30) :
    - le swagger décrit {"references": [{"id", "adviceRequestKey"}]} ;
    - l'intégration renvoie [{"externalId", "externalAdviceId", "status"}].
    Les deux sont acceptés tant que Focus n'a pas indiqué lequel fait foi.
    Tout autre format lève une erreur : renvoyer une liste vide ferait croire
    au workflow qu'aucun avis n'attend, ce qui est pire qu'un échec visible."""
    if isinstance(body, list):
        references = body
    elif isinstance(body, dict) and isinstance(body.get("references"), list):
        references = body["references"]
    else:
        raise APIError("format inattendu de la liste des avis Focus", data=body)
    return [
        {
            "external_id": reference.get("externalId", reference.get("id")),
            "advice_request_id": reference.get(
                "externalAdviceId", reference.get("adviceRequestKey")
            ),
            "status": reference.get("status"),
        }
        for reference in references
        if isinstance(reference, dict)
    ]


class Focus(BaseResource):
    """
    Connecteur iMio - Focus
    """

    url = models.URLField(
        max_length=255,
        blank=True,
        verbose_name="URL",
    )

    tenant = models.CharField(
        max_length=255,
        blank=True,
        verbose_name = "Tenant",
    )

    provider = models.CharField(
        max_length=255,
        blank=True,
        verbose_name="Provider",
    )

    client_id = models.CharField(
        max_length=255,
        blank=True,
        verbose_name="Client ID",
    )

    secret_id = models.CharField(
        max_length=1024,
        blank=True,
        verbose_name="Secret ID",
    )

    token_url = models.URLField(
        max_length=255,
        blank=True,
        verbose_name="URL du token",
        help_text=(
            "Laisser vide pour utiliser la route OIDC de l'hôte de l'URL : "
            "https://<hôte>/authentication/oidc/token"
        ),
    )

    debug = models.BooleanField(
        default=False,
        verbose_name="Mode debug",
        help_text=(
            "Joint le payload envoyé (données personnelles comprises) aux erreurs "
            "renvoyées par Focus. À ne pas activer en production."
        ),
    )

    wcs_api_username = models.CharField(
        max_length=255,
        blank=True,
        verbose_name="Identifiant de l'accès API w.c.s.",
        help_text=(
            "Accès API déclaré dans w.c.s., autorisé à lire les demandes : sert à "
            "récupérer les fichiers d'une demande pour les joindre au happening."
        ),
    )

    wcs_api_password = models.CharField(
        max_length=255,
        blank=True,
        verbose_name="Clé de l'accès API w.c.s.",
    )

    api_description = "Connecteur iMio - Focus"
    category = "Connecteurs iMio"

    # Identifiant improbable utilisé par check_status pour sonder l'API.
    STATUS_PROBE_ID = "__passerelle_status_check__"

    # L'environnement d'intégration Focus peut être lent à répondre : on relève
    # le timeout par défaut (sinon 5s) appliqué à tous les appels via self.requests.
    requests_timeout = 30

    class Meta:
        verbose_name = "Connecteur Focus"

    def _error_data(self, focus_error, payload):
        """Données jointes à une APIError : le payload envoyé n'y figure qu'en mode debug."""
        data = {"focus_error": focus_error}
        if self.debug:
            data["sent_payload"] = payload
        return data

    @property
    def url_api(self):
        return self.url + "api/"

    # Route d'authentification OIDC, servie à la racine de l'hôte, hors de
    # l'api-gateway (nouvelle authentification Focus annoncée le 16/11/2026).
    OIDC_TOKEN_PATH = "/authentication/oidc/token"

    @property
    def url_token(self):
        # L'ancienne route ({url}token, sous l'api-gateway) est abandonnée :
        # sans URL explicite, on dérive la route OIDC de l'hôte de l'URL de l'API.
        if self.token_url:
            return self.token_url
        parsed_url = urllib.parse.urlsplit(self.url)
        return f"{parsed_url.scheme}://{parsed_url.netloc}{self.OIDC_TOKEN_PATH}"

    @property
    def url_fileupload(self):
        return self.url_tenant + "fileupload/v1"

    @property
    def url_tenant(self):
        return self.url_api + self.tenant + "/"

    @property
    def url_oo_app(self):
        return self.url_tenant + "oo-app/v1"

    def make_requests_auth(self, session):
        # Appelée automatiquement par self.requests à chaque appel HTTP :
        # TokenAuth récupère le token, le met en cache (avec marge sur expires_in),
        # pose le header "Authorization: Bearer ..." et le purge en cas de 401.
        # auth=None : credentials dans le body + évite la récursion sur url_token.
        return TokenAuth(
            session=session,
            token_url=self.url_token,
            auth=None,
            data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.secret_id,
            },
        )

    def check_status(self):
        # Focus n'expose pas d'endpoint de santé dédié : on sonde la lecture d'un
        # happening dont l'identifiant n'existe pas. Le 404 attendu prouve que
        # l'URL, le tenant, le provider et le token sont bons — tout autre code
        # signale un vrai problème.
        # (advices/unconfirmed servait de sonde auparavant, mais il dépend des
        # scopes d'avis, accordés séparément : sans eux, son 401 marquait le
        # connecteur en erreur alors que les happenings fonctionnaient.)
        response = self.requests.get(
            f"{self.url_oo_app}/happenings/{self.provider}/{self.STATUS_PROBE_ID}",
        )
        if response.status_code == 404:
            return
        response.raise_for_status()

    @endpoint(
        name="create-happening",
        methods=["post", "patch"],
        perm="can_access",
        description="Créer ou mettre à jour un happening",
        long_description=(
            "external_id (paramètre d'URL) obligatoire pour les deux méthodes. "
            "POST : crée le happening (l'external_id est injecté dans happening.externalId). "
            "PATCH : met à jour le happening. Pas de mise à jour partielle : providerData "
            "doit être renvoyé complet (id, general et ses 7 champs, contact, location, "
            "audience, hindrance, mobility, activities, securityAndServices) et remplace "
            "l'existant. Le bloc happening est facultatif ; externalId et "
            "externalReference y sont interdits."
        ),
        display_order=2,
        display_category="Happenings",
        parameters={
            "external_id": {
                "description": "Identifiant externe du happening (obligatoire)",
                "example_value": "TEST-001",
            },
        },
    )
    def create_happening(self, request, external_id=None):
        try:
            payload = json.loads(request.body)
        except ValueError as e:
            raise APIError("could not decode body to json: %s" % e, http_status=400)
        # Purge des champs vides ("" / None) produits par WCS (default_if_none:"").
        payload = purge_empty_values(payload)
        # Datetimes naïfs = heure locale belge → conversion UTC (offset été/hiver auto).
        payload = localize_brussels_datetimes(payload)
        # activities.activities : chaîne (1 activité/ligne) ou liste → [{description}].
        payload = explode_activities(payload)
        # contacts : champs sources (_applicants/_contacts/_onsite) → contacts[].
        payload = explode_contacts(payload)
        if not external_id:
            raise APIError("external_id requis (paramètre d'URL)", http_status=400)
        # providerData.id = external_id : requis dès que providerData est fourni,
        # POST comme PATCH.
        provider_data = payload.get("providerData")
        if isinstance(provider_data, dict):
            provider_data["id"] = external_id
        if request.method == "PATCH":
            # Le PATCH happening n'autorise PAS externalId / externalReference
            # (immuables, portés par l'URL).
            response = self.requests.patch(
                f"{self.url_oo_app}/happenings/{self.provider}/{external_id}",
                json=payload,
            )
        else:
            # POST : externalId / externalReference requis dans happening.
            happening = payload.get("happening")
            if isinstance(happening, dict):
                happening["externalId"] = external_id
                happening["externalReference"] = external_id
            response = self.requests.post(
                f"{self.url_oo_app}/happenings/{self.provider}",
                json=payload,
            )
        if not response.ok:
            try:
                error_body = response.json()
            except ValueError:
                error_body = response.text
            raise APIError(
                "Focus a refusé le happening (HTTP %s)" % response.status_code,
                data=self._error_data(error_body, payload),
            )
        return {"status": response.status_code, "body": response.text}

    @endpoint(
        name="get-happening",
        methods=["get"],
        perm="can_access",
        description="Lire un happening",
        long_description="Récupérer un happening existant depuis Focus via son externalId.",
        display_order=3,
        display_category="Happenings",
        parameters={
            "external_id": {
                "description": "Identifiant externe du happening (celui envoyé à la création)",
                "example_value": "TEST-001",
            },
        },
    )
    def get_happening(self, request, external_id):
        response = self.requests.get(
            f"{self.url_oo_app}/happenings/{self.provider}/{external_id}",
        )
        if not response.ok:
            try:
                error_body = response.json()
            except ValueError:
                error_body = response.text
            raise APIError(
                "Focus a refusé la lecture du happening (HTTP %s)" % response.status_code,
                data=error_body,
            )
        return {"data": _json_body(response)}

    @endpoint(
        name="add-attachment",
        methods=["post"],
        perm="can_access",
        description="Joindre un PDF à un happening",
        long_description=(
            "Attache un document (PDF) à un happening existant. "
            "Body attendu : {\"external_id\": \"...\", \"pdf_base64\": \"...\", "
            "\"filename\": \"demande.pdf\", \"description\": \"\", \"type\": \"plan\", "
            "\"author\": \"\"}."
        ),
        display_order=3,
        display_category="Happenings",
    )
    def add_attachment(self, request):
        try:
            data = json.loads(request.body)
        except ValueError as e:
            raise APIError("could not decode body to json: %s" % e, http_status=400)

        external_id = data.get("external_id")
        pdf_base64 = data.get("pdf_base64")
        filename = data.get("filename")
        if not external_id:
            raise APIError("missing 'external_id'", http_status=400)
        if not pdf_base64:
            raise APIError("missing 'pdf_base64'", http_status=400)

        # WCS envoie un champ fichier comme un objet {filename, content_type, content}
        # (base64 dans 'content') plutôt qu'une simple chaîne : on l'extrait alors.
        mime_type = data.get("mime_type")
        if isinstance(pdf_base64, dict):
            file_obj = pdf_base64
            if not filename:
                filename = file_obj.get("filename")
            if not mime_type:
                mime_type = file_obj.get("content_type")
            pdf_base64 = (
                file_obj.get("content")
                or file_obj.get("b64_content")
                or file_obj.get("data")
            )
            if not pdf_base64:
                raise APIError(
                    "could not find base64 content in file object",
                    data={"received_keys": list(file_obj.keys())},
                    http_status=400,
                )
        try:
            pdf_bytes = base64.b64decode(pdf_base64)
        except (ValueError, TypeError) as e:
            raise APIError("invalid base64 in 'pdf_base64': %s" % e, http_status=400)

        return self._upload_attachment(
            external_id,
            pdf_bytes,
            filename=filename or "demande.pdf",
            mime_type=mime_type or "application/pdf",
            metadata={
                "id": data.get("id"),
                "description": data.get("description", ""),
                "type": data.get("type", "plan"),
                "author": data.get("author", ""),
                "created_on": data.get("created_on"),
            },
        )

    def _focus_request(self, method, url, **kwargs):
        """Appel à Focus ; une erreur réseau devient une TemporaryError."""
        try:
            return getattr(self.requests, method)(url, **kwargs)
        except requests.RequestException as e:
            raise TemporaryError("Focus injoignable : %s" % e)

    @staticmethod
    def _focus_error(response, message, data=None):
        error_class = TemporaryError if _is_temporary_status(response.status_code) else APIError
        return error_class(message, data=data)

    def _upload_attachment(
        self, external_id, content, filename, mime_type, metadata, wait_attempts=5, wait_delay=0.5
    ):
        """Joint un fichier à un happening (flux Focus en 5 étapes).

        Lève TemporaryError sur un échec passager (réseau, 5xx, 429), APIError
        sur un refus. wait_attempts/wait_delay bornent l'attente de l'état
        "completed" : courte pour un appel synchrone, plus longue en tâche de fond."""
        # Étape 1 : demander un handler d'upload à Focus.
        # createdOn et id sont marqués optionnels dans le swagger mais exigés par Focus.
        now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        handler_resp = self._focus_request(
            "post",
            f"{self.url_oo_app}/happenings/{self.provider}/{external_id}/attachmentHandler",
            json={
                "id": str(metadata.get("id") or uuid.uuid4().hex),
                "fileName": filename,
                "mimeType": mime_type,
                "description": metadata.get("description") or "",
                "type": metadata.get("type") or "plan",
                "author": metadata.get("author") or "",
                "createdOn": metadata.get("created_on") or now_iso,
            },
        )
        if not handler_resp.ok:
            try:
                error_body = handler_resp.json()
            except ValueError:
                error_body = handler_resp.text
            raise self._focus_error(
                handler_resp,
                "Focus a refusé la demande de handler (HTTP %s)" % handler_resp.status_code,
                data=error_body,
            )
        handler = _json_body(handler_resp)

        # Étape 2 : échanger le handler contre un ticket d'upload auprès de l'API
        # media. Le corps attendu est la réponse complète de l'étape 1, et la
        # réponse porte le fileupload.id — le seul identifiant que fileupload/v1
        # accepte (le handler.id, opaque, n'en est pas un).
        fileupload_resp = self._focus_request(
            "post",
            f"{self.url_tenant}media/v1/attachments/file_upload",
            json=handler,
        )
        if not fileupload_resp.ok:
            raise self._focus_error(
                fileupload_resp,
                "Focus a refusé la création du ticket d'upload (HTTP %s)"
                % fileupload_resp.status_code,
                data={"focus_error": _json_body(fileupload_resp), "handler": handler},
            )
        fileupload = _json_body(fileupload_resp)
        upload_id = None
        if isinstance(fileupload, dict):
            upload_id = (fileupload.get("fileupload") or {}).get("id")
        if not upload_id:
            raise APIError(
                "fileupload.id absent de la réponse de l'API media",
                data={"media_response": fileupload},
            )
        quoted_upload_id = urllib.parse.quote(str(upload_id), safe="")

        # Étape 3 : URL d'upload signée, valable 60 secondes.
        loc_resp = self._focus_request(
            "get",
            f"{self.url_fileupload}/uploads/{quoted_upload_id}/upload_location",
        )
        if not loc_resp.ok:
            raise self._focus_error(
                loc_resp,
                "Échec récupération de l'upload_location (HTTP %s)" % loc_resp.status_code,
                data={"focus_error": _json_body(loc_resp), "upload_id": upload_id},
            )
        location = None
        loc_body = _json_body(loc_resp)
        if isinstance(loc_body, dict):
            location = loc_body.get("location")
        if not location:
            raise APIError("upload_location absente de la réponse", data=loc_body)

        # Étape 4 : PUT du binaire (multipart non supporté). La location renvoyée
        # par Focus est inexploitable telle quelle : ses trois premiers fragments
        # (api/v1/<tenant>) sont à retirer, le reste se greffe sur fileupload/v1.
        # L'URL est signée (expires + signature) mais le token reste exigé.
        parsed_location = urllib.parse.urlsplit(location)
        upload_path = "/".join(parsed_location.path.strip("/").split("/")[3:])
        upload_url = f"{self.url_fileupload}/{upload_path}"
        if parsed_location.query:
            upload_url += "?" + parsed_location.query
        put_resp = self._focus_request(
            "put",
            upload_url,
            data=content,
            headers={"Content-Type": "application/octet-stream"},
        )
        if not put_resp.ok:
            raise self._focus_error(
                put_resp,
                "Échec de l'upload du binaire (HTTP %s)" % put_resp.status_code,
                data={"focus_error": put_resp.text, "upload_url": upload_url},
            )

        # Étape 5 : le PUT répond 202, le traitement est donc asynchrone — on
        # attend que le ticket passe à "completed" au lieu de lire un état
        # intermédiaire et de conclure trop vite que tout s'est bien passé.
        state = None
        failure = None
        for attempt in range(wait_attempts):
            if attempt:
                time.sleep(wait_delay)
            # Le binaire est déjà chez Focus : une erreur passagère ici ne doit
            # pas faire retenter tout l'envoi (doublon), on interroge à nouveau.
            try:
                status_resp = self._focus_request(
                    "get", f"{self.url_fileupload}/uploads/{quoted_upload_id}"
                )
            except TemporaryError:
                continue
            if not status_resp.ok:
                continue
            status_body = _json_body(status_resp)
            if not isinstance(status_body, dict):
                continue
            state = status_body.get("state")
            failure = status_body.get("failure")
            if failure or state == "completed":
                break
        if failure:
            raise APIError(
                "Focus signale un échec de l'upload",
                data={"upload_id": upload_id, "failure": failure},
            )
        if state != "completed":
            raise APIError(
                "Focus n'a pas confirmé l'upload (state=%s)" % state,
                data={"upload_id": upload_id, "state": state},
            )
        return {
            "status": "ok",
            "upload_id": upload_id,
            "upload_url": upload_url,
            "upload_status": put_resp.status_code,
            "state": state,
        }

    # --- Fichiers d'une demande w.c.s. --------------------------------------

    # Une tâche de fond retente un envoi en échec passager toutes les 10 minutes,
    # pendant 24 heures au plus.
    ATTACHMENT_RETRY_DELAY = 600
    ATTACHMENT_RETRY_LIFETIME = datetime.timedelta(hours=24)
    # Paramètres w.c.s. qui désignent les fichiers à envoyer (comme iA.Délib).
    FILES_KEYS = ("simple_files", "blocs_of_files", "workflow_files")

    def _fetch_wcs_demand(self, api_url):
        """Lit une demande w.c.s. (fichiers compris) avec l'accès API du connecteur."""
        if not (self.wcs_api_username and self.wcs_api_password):
            raise APIError("accès API w.c.s. non configuré dans le connecteur", http_status=400)
        try:
            response = self.requests.get(
                api_url,
                auth=(self.wcs_api_username, self.wcs_api_password),
                headers={"Accept": "application/json"},
            )
        except requests.RequestException as e:
            raise TemporaryError("w.c.s. injoignable : %s" % e)
        if not response.ok:
            error_class = TemporaryError if _is_temporary_status(response.status_code) else APIError
            raise error_class(
                "w.c.s. a refusé la lecture de la demande (HTTP %s)" % response.status_code,
                data={"api_url": api_url, "wcs_error": _json_body(response)},
            )
        demand = _json_body(response)
        if not isinstance(demand, dict):
            raise APIError("réponse w.c.s. inattendue", data={"api_url": api_url})
        return demand

    def _wcs_field_labels(self, api_url):
        """Libellés des champs (varname → libellé) d'après le schéma w.c.s. du
        formulaire, pour décrire chaque pièce jointe. Au mieux : {} si
        indisponible, la description se rabat alors sur le nom de variable."""
        match = re.match(r"^(?P<base>.*/api/)(?P<kind>forms|cards)/(?P<slug>[^/]+)/[^/]+/?$", api_url)
        if not match:
            return {}
        if match.group("kind") == "forms":
            schema_url = "%sformdefs/%s/schema" % (match.group("base"), match.group("slug"))
        else:
            schema_url = "%scards/%s/@schema" % (match.group("base"), match.group("slug"))
        try:
            response = self.requests.get(
                schema_url,
                auth=(self.wcs_api_username, self.wcs_api_password),
                headers={"Accept": "application/json"},
            )
            schema = response.json() if response.ok else {}
        except (requests.RequestException, ValueError):
            return {}
        labels = {}
        workflow_fields = (schema.get("workflow") or {}).get("fields") or []
        for field in (schema.get("fields") or []) + workflow_fields:
            if isinstance(field, dict) and field.get("varname") and field.get("label"):
                labels.setdefault(field["varname"], field["label"])
        return labels

    @staticmethod
    def _select_files(demand, selection):
        """Fichiers de la demande à envoyer, sous forme [(chemin, fichier)].

        Sans sélection, tous les fichiers de la demande. Sinon, uniquement ceux
        des champs nommés (même convention qu'iA.Délib) : simple_files et
        blocs_of_files désignent des champs du formulaire (fichier ou bloc),
        workflow_files des champs de workflow. Les doublons (même contenu,
        présent à plusieurs endroits du JSON) ne sont gardés qu'une fois."""
        roots = []
        for key in ("simple_files", "blocs_of_files"):
            for name in selection.get(key) or []:
                roots.append(["fields", name])
                roots.append(["fields", "%s_raw" % name])
        for name in selection.get("workflow_files") or []:
            roots.append(["workflow", "fields", name])
            roots.append(["workflow", "fields", "%s_raw" % name])
        if not any(selection.get(key) for key in Focus.FILES_KEYS):
            roots = [[]]

        files = []
        seen = set()
        for root in roots:
            for path, file_obj in find_files(get_at_path(demand, root), root):
                digest = file_sha256(file_obj)
                if digest not in seen:
                    seen.add(digest)
                    files.append((path, file_obj, digest))
        return files

    @staticmethod
    def _field_name(path):
        """Nom de variable du champ qui porte le fichier, d'après son chemin."""
        names = [p for p in path if isinstance(p, str) and p not in ("fields", "workflow")]
        name = names[0] if names else ""
        return name[: -len("_raw")] if name.endswith("_raw") else name

    @endpoint(
        name="add-form-attachments",
        methods=["post"],
        perm="can_access",
        description="Joindre les fichiers d'une demande w.c.s. à un happening",
        long_description=(
            "Lit la demande w.c.s. (accès API du connecteur), puis programme une tâche "
            "de fond par fichier pour le joindre au happening. Body attendu : "
            "{\"external_id\": \"...\", \"api_url\": \"{{ form_api_url }}\"}. "
            "Optionnel : simple_files, blocs_of_files, workflow_files (listes de noms "
            "de variables ; tous les fichiers de la demande si aucune n'est fournie), "
            "type (défaut \"document\"), author. Un fichier déjà programmé pour ce "
            "happening n'est pas renvoyé ; un type de fichier refusé par Focus est ignoré."
        ),
        display_order=4,
        display_category="Happenings",
    )
    def add_form_attachments(self, request):
        try:
            data = json.loads(request.body)
        except ValueError as e:
            raise APIError("could not decode body to json: %s" % e, http_status=400)
        external_id = data.get("external_id")
        api_url = data.get("api_url")
        if not external_id:
            raise APIError("missing 'external_id'", http_status=400)
        if not api_url:
            raise APIError("missing 'api_url'", http_status=400)
        for key in self.FILES_KEYS:
            if isinstance(data.get(key), str):
                # w.c.s. peut envoyer « a,b » plutôt qu'une liste.
                data[key] = [name.strip() for name in data[key].split(",") if name.strip()]

        demand = self._fetch_wcs_demand(api_url)
        files = self._select_files(demand, data)
        labels = self._wcs_field_labels(api_url) if files else {}
        deadline = (timezone.now() + self.ATTACHMENT_RETRY_LIFETIME).isoformat()

        queued, already_queued, skipped = [], [], []
        for path, file_obj, digest in files:
            filename = file_obj.get("filename") or "document"
            mime_type = resolve_mime_type(file_obj.get("content_type"), filename)
            if not mime_type:
                skipped.append({"filename": filename, "content_type": file_obj.get("content_type")})
                continue
            natural_id = "attachment:%s:%s" % (external_id, digest)
            if self.jobs_set().filter(natural_id=natural_id).exclude(status="failed").exists():
                already_queued.append(filename)
                continue
            field_name = self._field_name(path)
            self.add_job(
                "send_form_attachment",
                natural_id=natural_id,
                external_id=external_id,
                api_url=api_url,
                path=path,
                sha256=digest,
                filename=filename,
                mime_type=mime_type,
                metadata={
                    "description": (labels.get(field_name) or field_name)[:1000],
                    "type": data.get("type") or "document",
                    "author": data.get("author") or "",
                },
                deadline=deadline,
            )
            queued.append(filename)
        return {"data": {"queued": queued, "already_queued": already_queued, "skipped": skipped}}

    def send_form_attachment(
        self, external_id, api_url, path, sha256, filename, mime_type, metadata, deadline
    ):
        """Tâche de fond : relit la demande w.c.s. et joint un fichier au happening.

        Seules des références sont stockées dans la tâche, jamais le contenu :
        le fichier est relu dans w.c.s. au moment de l'envoi. Un échec passager
        est retenté jusqu'à l'échéance ; un refus fait échouer la tâche."""
        try:
            demand = self._fetch_wcs_demand(api_url)
            file_obj = get_at_path(demand, path)
            if not isinstance(file_obj, dict) or "content" not in file_obj or file_sha256(file_obj) != sha256:
                # Le fichier a pu changer de place dans le JSON : on le cherche par contenu.
                file_obj = next(
                    (f for dummy, f in find_files(demand) if file_sha256(f) == sha256),
                    None,
                )
            if file_obj is None:
                raise APIError(
                    "fichier introuvable dans la demande w.c.s.",
                    data={"filename": filename, "api_url": api_url},
                )
            result = self._upload_attachment(
                external_id,
                base64.b64decode(file_obj["content"]),
                filename=filename,
                mime_type=mime_type,
                metadata=metadata,
                wait_attempts=30,
                wait_delay=2,
            )
        except TemporaryError:
            if timezone.now() < datetime.datetime.fromisoformat(deadline):
                raise SkipJob(after_timestamp=self.ATTACHMENT_RETRY_DELAY)
            raise
        return {"status_info": {"filename": filename, "upload_id": result["upload_id"]}}

    # --- Demandes d'avis ---------------------------------------------------

    # Choix proposés à l'avis quand l'appelant n'en fournit pas. Les `value`
    # sont libres côté Focus : c'est ce qui revient dans advice.advice.
    DEFAULT_ADVICE_OPTIONS = [
        {"label": "Favorable", "value": "positive"},
        {"label": "Défavorable", "value": "negative"},
    ]

    @endpoint(
        name="create-advice-request",
        methods=["post"],
        perm="can_access",
        description="Demander un avis sur un happening",
        long_description=(
            "advice_request_id est choisi par l'appelant : il identifie la demande et rend "
            "l'appel idempotent (si l'id est déjà pris, Focus répond 409 et l'endpoint "
            'renvoie status="already_exists" plutôt qu'"'"'une erreur). Corps : {"type": '
            '"Avis police", "options": [{"label": …, "value": …, "fields": […]}], '
            '"attachments": {"allowedTypes": ["PDF"], "maxAmount": 5}}. Sans "options", '
            "Favorable/Défavorable sont proposés."
        ),
        display_order=4,
        display_category="Avis",
        parameters={
            "external_id": {
                "description": "Identifiant externe du happening",
                "example_value": "TEST-001",
            },
            "advice_request_id": {
                "description": "Identifiant de la demande d'avis, choisi par l'appelant",
                "example_value": "avis-police-001",
            },
        },
    )
    def create_advice_request(self, request, external_id, advice_request_id):
        try:
            data = json.loads(request.body) if request.body else {}
        except ValueError as e:
            raise APIError("could not decode body to json: %s" % e, http_status=400)

        advice_type = data.get("type")
        if not advice_type:
            raise APIError("missing 'type'", http_status=400)
        options = data.get("options") or self.DEFAULT_ADVICE_OPTIONS
        if not isinstance(options, list) or len(options) < 2:
            raise APIError(
                "'options' doit être une liste d'au moins deux choix",
                data={"received": options},
                http_status=400,
            )
        for option in options:
            if not isinstance(option, dict) or not option.get("label") or not option.get("value"):
                raise APIError(
                    "chaque option attend 'label' et 'value'",
                    data={"received": option},
                    http_status=400,
                )
            # w.c.s. envoie "true" et "500" en chaînes, Focus attend un booléen
            # et un nombre : on rétablit les types plutôt que de récolter un 422.
            for field in option.get("fields") or []:
                if not isinstance(field, dict):
                    continue
                if "required" in field:
                    field["required"] = _coerce_bool(field["required"])
                if "maxLength" in field:
                    field["maxLength"] = _coerce_int(field["maxLength"])
        payload = {"type": advice_type, "options": options}
        attachments = data.get("attachments")
        if attachments:
            if isinstance(attachments, dict) and "maxAmount" in attachments:
                attachments["maxAmount"] = _coerce_int(attachments["maxAmount"])
            payload["attachments"] = attachments

        response = self.requests.put(
            f"{self.url_oo_app}/happenings/{self.provider}/{external_id}"
            f"/adviceRequests/{advice_request_id}",
            json=payload,
        )
        # 409 : une demande porte déjà cet id — l'appel est rejouable sans dégât.
        if response.status_code == 409:
            return {"status": "already_exists", "advice_request_id": advice_request_id}
        if not response.ok:
            raise APIError(
                "Focus a refusé la demande d'avis (HTTP %s)" % response.status_code,
                data=self._error_data(_json_body(response), payload),
            )
        return {"status": "created", "advice_request_id": advice_request_id}

    @endpoint(
        name="get-unconfirmed-advices",
        methods=["get"],
        perm="can_access",
        description="Lister les avis rendus mais pas encore confirmés",
        long_description=(
            "Renvoie les demandes d'avis dont l'avis est disponible. Une référence y reste "
            "tant que confirm-advice n'a pas été appelé : le relevé est donc rejouable."
        ),
        display_order=5,
        display_category="Avis",
    )
    def get_unconfirmed_advices(self, request):
        response = self.requests.get(
            f"{self.url_oo_app}/happenings/{self.provider}/advices/unconfirmed",
        )
        if not response.ok:
            raise APIError(
                "Focus a refusé la liste des avis (HTTP %s)" % response.status_code,
                data=_json_body(response),
            )
        return {"data": normalize_unconfirmed_advices(_json_body(response))}

    @endpoint(
        name="get-advice",
        methods=["get"],
        perm="can_access",
        description="Lire un avis",
        long_description=(
            "Renvoie l'avis et son confirmation_token. Ce token est à repasser à "
            "confirm-advice : il verrouille la version lue, et Focus refuse la "
            "confirmation (409) si l'avis a changé entre-temps."
        ),
        display_order=6,
        display_category="Avis",
        parameters={
            "external_id": {
                "description": "Identifiant externe du happening",
                "example_value": "TEST-001",
            },
            "advice_request_id": {
                "description": "Identifiant de la demande d'avis",
                "example_value": "avis-police-001",
            },
        },
    )
    def get_advice(self, request, external_id, advice_request_id):
        response = self.requests.get(
            f"{self.url_oo_app}/happenings/{self.provider}/{external_id}"
            f"/adviceRequests/{advice_request_id}/advice",
        )
        if not response.ok:
            raise APIError(
                "Focus a refusé la lecture de l'avis (HTTP %s)" % response.status_code,
                data=_json_body(response),
            )
        body = _json_body(response)
        if not isinstance(body, dict):
            raise APIError("réponse inattendue de Focus", data=body)
        advice = body.get("advice") or {}
        return {
            "data": {
                "confirmation_token": body.get("confirmationToken"),
                "author": advice.get("author"),
                "advice_time": advice.get("adviceTime"),
                "advice": advice.get("advice"),
                "fields": advice.get("fields") or {},
                "attachments": [
                    {
                        "name": attachment.get("name"),
                        "description": attachment.get("description"),
                        "attachment_id": attachment.get("attachmentId"),
                    }
                    for attachment in (advice.get("attachments") or [])
                    if isinstance(attachment, dict)
                ],
            }
        }

    @endpoint(
        name="get-advice-attachment",
        methods=["get"],
        perm="can_access",
        description="Récupérer une pièce jointe d'un avis",
        long_description=(
            "Renvoie le fichier sous la forme attendue par un champ fichier w.c.s. "
            "(filename, content_type, content en base64). attachment_id et filename "
            "proviennent de get-advice."
        ),
        display_order=7,
        display_category="Avis",
        parameters={
            "external_id": {
                "description": "Identifiant externe du happening",
                "example_value": "TEST-001",
            },
            "advice_request_id": {
                "description": "Identifiant de la demande d'avis",
                "example_value": "avis-police-001",
            },
            "attachment_id": {
                "description": "Identifiant de la pièce jointe (donné par get-advice)",
                "example_value": "550e8400-e29b-41d4-a716-446655440000",
            },
            "filename": {
                "description": "Nom de fichier à renvoyer (par défaut celui de l'avis)",
                "example_value": "rapport.pdf",
            },
        },
    )
    def get_advice_attachment(
        self, request, external_id, advice_request_id, attachment_id, filename=None
    ):
        # Contrairement à l'envoi de pièces jointes, Focus renvoie ici le binaire
        # directement : pas d'URL signée ni de ticket d'upload.
        response = self.requests.get(
            f"{self.url_oo_app}/happenings/{self.provider}/{external_id}"
            f"/adviceRequests/{advice_request_id}/advice/attachments/{attachment_id}",
        )
        if not response.ok:
            raise APIError(
                "Focus a refusé la pièce jointe (HTTP %s)" % response.status_code,
                data={"focus_error": response.text, "attachment_id": attachment_id},
            )
        return {
            "data": {
                "filename": filename or attachment_id,
                "content_type": response.headers.get(
                    "Content-Type", "application/octet-stream"
                ),
                "content": base64.b64encode(response.content).decode(),
            }
        }

    @endpoint(
        name="confirm-advice",
        methods=["post"],
        perm="can_access",
        description="Confirmer la prise en compte d'un avis",
        long_description=(
            "À appeler une fois l'avis enregistré côté w.c.s. : la référence disparaît "
            'alors de get-unconfirmed-advices. Corps : {"confirmation_token": "…"} tel que '
            "renvoyé par get-advice."
        ),
        display_order=8,
        display_category="Avis",
        parameters={
            "external_id": {
                "description": "Identifiant externe du happening",
                "example_value": "TEST-001",
            },
            "advice_request_id": {
                "description": "Identifiant de la demande d'avis",
                "example_value": "avis-police-001",
            },
        },
    )
    def confirm_advice(self, request, external_id, advice_request_id):
        try:
            data = json.loads(request.body) if request.body else {}
        except ValueError as e:
            raise APIError("could not decode body to json: %s" % e, http_status=400)
        token = data.get("confirmation_token") or data.get("confirmationToken")
        if not token:
            raise APIError("missing 'confirmation_token'", http_status=400)

        response = self.requests.post(
            f"{self.url_oo_app}/happenings/{self.provider}/{external_id}"
            f"/adviceRequests/{advice_request_id}/confirmAdvice",
            json={"confirmationToken": token},
        )
        # 409 : l'avis a changé depuis la lecture — le token ne vaut plus rien.
        if response.status_code == 409:
            raise APIError(
                "l'avis a changé depuis sa lecture : rappeler get-advice pour obtenir "
                "un nouveau confirmation_token avant de confirmer",
                data=_json_body(response),
            )
        if not response.ok:
            raise APIError(
                "Focus a refusé la confirmation (HTTP %s)" % response.status_code,
                data=_json_body(response),
            )
        return {"status": "confirmed", "advice_request_id": advice_request_id}

    @endpoint(
        name="repeal-advice-request",
        methods=["post"],
        perm="can_access",
        description="Annuler une demande d'avis",
        long_description=(
            "À appeler quand la demande est abandonnée côté w.c.s., pour que l'avis ne "
            "soit plus attendu côté Focus."
        ),
        display_order=9,
        display_category="Avis",
        parameters={
            "external_id": {
                "description": "Identifiant externe du happening",
                "example_value": "TEST-001",
            },
            "advice_request_id": {
                "description": "Identifiant de la demande d'avis",
                "example_value": "avis-police-001",
            },
        },
    )
    def repeal_advice_request(self, request, external_id, advice_request_id):
        response = self.requests.post(
            f"{self.url_oo_app}/happenings/{self.provider}/{external_id}"
            f"/adviceRequests/{advice_request_id}/repeal",
            json={},
        )
        if not response.ok:
            raise APIError(
                "Focus a refusé l'annulation de la demande d'avis (HTTP %s)"
                % response.status_code,
                data=_json_body(response),
            )
        return {"status": "repealed", "advice_request_id": advice_request_id}
