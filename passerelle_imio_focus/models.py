import base64
import datetime
import hashlib
import json
import re
import urllib.parse
import uuid
from zoneinfo import ZoneInfo

from django.db import models
from passerelle.base.models import BaseResource
from passerelle.utils.api import endpoint
from passerelle.utils.jsonresponse import APIError
from passerelle.utils.http_authenticators import TokenAuth


class ScopedTokenAuth(TokenAuth):
    """TokenAuth qui distingue les tokens par scope dans la clé de cache
    (le TokenAuth de base ne tient pas compte du scope, d'où des collisions
    entre un token sans scope et un token scopé sur le même token_url)."""

    def get_cache_key(self):
        scope = (self.request_args.get("data") or {}).get("scope", "")
        return super().get_cache_key() + ":" + hashlib.sha256(scope.encode()).hexdigest()


_BRUSSELS_TZ = ZoneInfo("Europe/Brussels")
# datetime ISO sans information de fuseau (ni 'Z' ni offset)
_NAIVE_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?(\.\d+)?$")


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
        verbose_name="Tenant",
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

    api_description = "Connecteur iMio - Focus"
    category = "Connecteurs iMio"

    # L'environnement d'intégration Focus peut être lent à répondre : on relève
    # le timeout par défaut (sinon 5s) appliqué à tous les appels via self.requests.
    requests_timeout = 30

    # Scopes de l'API Focus Upload (fileupload/v1), distincts des scopes oo-app.
    FILEUPLOAD_SCOPES = (
        "fileupload.uploads/:uploadid/upload_location.get "
        "fileupload.uploads/:id/blob.put "
        "fileupload.uploads/:uploadid.get"
    )

    class Meta:
        verbose_name = "Connecteur Focus"

    @property
    def url_api(self):
        return self.url + "api/"

    @property
    def url_token(self):
        return self.url + "token"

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
        # Focus n'expose pas d'endpoint de santé dédié : on sonde le GET le plus
        # léger (advices/unconfirmed), qui valide d'un coup l'URL, le tenant,
        # le token (auth) et le provider. raise_for_status() lève si KO.
        response = self.requests.get(
            f"{self.url_oo_app}/happenings/{self.provider}/advices/unconfirmed",
        )
        response.raise_for_status()

    @endpoint(
        name="create-happening",
        methods=["post", "patch"],
        perm="can_access",
        description="Créer ou mettre à jour un happening",
        long_description=(
            "external_id (paramètre d'URL) obligatoire pour les deux méthodes. "
            "POST : crée le happening (l'external_id est injecté dans happening.externalId). "
            "PATCH : met à jour le happening (corps partiel accepté)."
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
                data={"focus_error": error_body, "sent_payload": payload},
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
        try:
            happening = response.json()
        except ValueError:
            happening = response.text
        # Focus peut renvoyer un JSON double-encodé (une chaîne JSON) : on la re-parse.
        if isinstance(happening, str):
            try:
                happening = json.loads(happening)
            except ValueError:
                pass
        return {"data": happening}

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
        if isinstance(pdf_base64, dict):
            file_obj = pdf_base64
            if not filename:
                filename = file_obj.get("filename")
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

        # Étape 1 : demander un handler d'upload à Focus.
        # createdOn et id sont marqués optionnels dans le swagger mais exigés par Focus.
        now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        handler_resp = self.requests.post(
            f"{self.url_oo_app}/happenings/{self.provider}/{external_id}/attachmentHandler",
            json={
                "id": str(data.get("id") or uuid.uuid4().hex),
                "fileName": filename or "demande.pdf",
                "mimeType": "application/pdf",
                "description": data.get("description", ""),
                "type": data.get("type", "plan"),
                "author": data.get("author", ""),
                "createdOn": data.get("created_on") or now_iso,
            },
        )
        if not handler_resp.ok:
            try:
                error_body = handler_resp.json()
            except ValueError:
                error_body = handler_resp.text
            raise APIError(
                "Focus a refusé la demande de handler (HTTP %s)" % handler_resp.status_code,
                data=error_body,
            )
        try:
            handler = handler_resp.json()
        except ValueError:
            handler = handler_resp.text
        # Focus renvoie un JSON double-encodé (une chaîne JSON) : on la re-parse.
        if isinstance(handler, str):
            try:
                handler = json.loads(handler)
            except ValueError:
                pass

        # Le handler.id (sous-objet "handler") est l'uploadId de l'API Focus Upload.
        handler_obj = handler.get("handler") if isinstance(handler, dict) else None
        upload_id = None
        if isinstance(handler_obj, dict):
            upload_id = handler_obj.get("id") or handler_obj.get("handler_id")
        elif isinstance(handler_obj, str):
            upload_id = handler_obj
        if not upload_id and isinstance(handler, dict):
            for key in ("handler_id", "handlerId", "id"):
                v = handler.get(key)
                if isinstance(v, str) and v:
                    upload_id = v
                    break
        if not upload_id:
            return {
                "status": "handler_only",
                "message": "uploadId (handler.id) introuvable ; sous-objet handler ci-dessous.",
                "handler_inner": handler_obj,
                "handler_response": handler,
            }

        # Étape 2 : récupérer une URL d'upload signée (valable 60 s) auprès de
        # l'API Focus Upload (fileupload/v1). uploadId = fileId (UUID propre,
        # récupérable via get-happening) si fourni, sinon handler.id. Token scopé
        # par ressource (placeholders :uploadid / :id substitués par l'uploadId).
        #
        # TODO (upload bloqué — en attente réponse support Focus) :
        #   L'auth est résolue (token client_credentials scopé par ressource avec
        #   un UUID substitué : on est passé de 401 à 404). Reste à obtenir le BON
        #   uploadId : le fileId du happening donne 404 (pas d'upload pour cet id),
        #   et le handler.id opaque est inutilisable dans un scope.
        #   Il manque probablement une étape de CRÉATION d'upload (cf.
        #   uploadfile.yml : POST /uploads/multipartupload/... ) qui renverrait un
        #   uploadId UUID, à insérer ICI avant le GET upload_location.
        upload_resource_id = data.get("file_id") or upload_id
        scope = (
            self.FILEUPLOAD_SCOPES
            .replace(":uploadid", upload_resource_id)
            .replace(":id", upload_resource_id)
        )
        fileupload_auth = ScopedTokenAuth(
            session=self.requests,
            token_url=self.url_token,
            auth=None,
            data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.secret_id,
                "scope": scope,
            },
        )
        loc_resp = self.requests.get(
            f"{self.url_fileupload}/uploads/{urllib.parse.quote(upload_resource_id, safe='')}/upload_location",
            auth=fileupload_auth,
        )
        if not loc_resp.ok:
            try:
                loc_error = loc_resp.json()
            except ValueError:
                loc_error = loc_resp.text
            granted_scope = None
            try:
                token_header = fileupload_auth.fetch_token_header()
                jwt_payload = token_header.split(" ", 1)[1].split(".")[1]
                jwt_payload += "=" * (-len(jwt_payload) % 4)
                claims = json.loads(base64.urlsafe_b64decode(jwt_payload))
                granted_scope = claims.get("scope") or claims.get("scopes") or claims.get("scp")
            except Exception:
                pass
            raise APIError(
                "Échec récupération de l'upload_location (HTTP %s)" % loc_resp.status_code,
                data={
                    "focus_error": loc_error,
                    "upload_resource_id": upload_resource_id,
                    "granted_scope": granted_scope,
                },
            )
        try:
            location = (loc_resp.json() or {}).get("location")
        except ValueError:
            location = None
        if not location:
            raise APIError("upload_location absente de la réponse", data=loc_resp.text)
        # La location renvoyée est relative au host api-gateway.
        if not location.startswith("http"):
            location = urllib.parse.urljoin(self.url, location)

        # Étape 3 : PUT du binaire en application/octet-stream (multipart non
        # supporté). L'URL est signée (expires + signature) : pas de Bearer.
        put_resp = self.requests.put(
            location,
            data=pdf_bytes,
            headers={"Content-Type": "application/octet-stream"},
            auth=None,
        )
        if not put_resp.ok:
            raise APIError(
                "Échec de l'upload du binaire (HTTP %s)" % put_resp.status_code,
                data=put_resp.text,
            )
        return {
            "status": "ok",
            "upload_id": upload_id,
            "upload_location": location,
            "upload_status": put_resp.status_code,
        }
