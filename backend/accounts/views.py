import logging
import mimetypes
import os

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status, generics, filters
from rest_framework.exceptions import ValidationError
from django.conf import settings
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from rest_framework.throttling import AnonRateThrottle, ScopedRateThrottle
from django.contrib.auth import login, logout
from django.http import FileResponse
from django.middleware.csrf import get_token
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator
from django.db import transaction
from django.db.models import Count, Q
from django.utils.timezone import now
from .company_logo import clean_logo, company_logo_url
from .models import CompanyProfile, CompanyVerificationDocument, User
from .permissions import IsActiveCompany
from .throttles import AccountScopedRateThrottle
from .otp import (
    OTPCooldownError,
    OTPDeliveryError,
    OTPError,
    OTPTooManyAttemptsError,
    request_otp,
    verify_otp,
)
from .serializers import (
    LoginSerializer,
    CompanySignupSerializer,
    EntitySerializer,
    VerificationQueueSerializer,
    VerificationActionSerializer,
    OTPVerifySerializer,
    OTPResendSerializer,
    profile_details,
)

logger = logging.getLogger(__name__)


# ------------------------------------------------------------------
# Verification-document upload validation
# ------------------------------------------------------------------

# extension -> accepted leading bytes. Extension alone is client-controlled,
# so the file header is checked too.
_ALLOWED_VERIFICATION_TYPES = {
    ".pdf": (b"%PDF",),
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
}


def validate_verification_uploads(files):
    """Reject oversized, excessive or non PDF/PNG/JPG signup documents."""
    max_files = settings.VERIFICATION_DOC_MAX_FILES
    max_bytes = settings.VERIFICATION_DOC_MAX_BYTES

    if len(files) > max_files:
        raise ValidationError(
            {"documents": [f"You can upload at most {max_files} documents."]}
        )

    for f in files:
        ext = os.path.splitext(f.name or "")[1].lower()
        signatures = _ALLOWED_VERIFICATION_TYPES.get(ext)
        if signatures is None:
            raise ValidationError(
                {"documents": [f"'{f.name}': only PDF, PNG and JPG files are allowed."]}
            )
        if f.size > max_bytes:
            raise ValidationError(
                {"documents": [
                    f"'{f.name}' is larger than {max_bytes // (1024 * 1024)} MB."
                ]}
            )
        f.seek(0)
        head = f.read(8)
        f.seek(0)
        if not any(head.startswith(sig) for sig in signatures):
            raise ValidationError(
                {"documents": [f"'{f.name}' does not look like a valid {ext[1:].upper()} file."]}
            )


@method_decorator(csrf_exempt, name="dispatch")
class LoginView(APIView):
    authentication_classes = []
    permission_classes = []
    # Per-account (email) + per-IP flood control.
    throttle_classes = [AccountScopedRateThrottle, AnonRateThrottle]
    throttle_scope = "login"

    def post(self, request):
        serializer = LoginSerializer(
            data=request.data,
            context={"request": request}
        )
        serializer.is_valid(raise_exception=True)

        user = serializer.validated_data["user"]
        login(request, user)

        company = getattr(user, "company", None)
        role = "admin" if (user.is_staff or user.is_superuser) else "company"

        response_data = {
            "message": "Login successful",
            "email": user.email,
            "is_staff": user.is_staff,
            "is_superuser": user.is_superuser,
            "role": role,
            "company_details": {
                "id": company.id,
                "organisation_name": company.organisation_name,
                "status": company.status,
                "entity_type": company.entity_type,
            } if company else None,
            # Details for the Profile page: "user" and "organisation".
            **profile_details(request, user),
        }

        return Response(response_data, status=status.HTTP_200_OK)


class MeView(APIView):
    """
    GET /api/auth/me/

    Profile details of the signed-in user, the same as in the login reply, so
    the Profile page is up to date without signing in again.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(profile_details(request, request.user))


class CompanyLogoView(APIView):
    """
    POST   /api/auth/company/logo/   multipart, field "logo": save or replace
    DELETE /api/auth/company/logo/   remove

    Always works on the logo of the signed-in user's own organisation.
    """
    permission_classes = [IsActiveCompany]
    parser_classes = [MultiPartParser]

    @staticmethod
    def _set_logo(company, new_logo):
        """Save the new logo (None = no logo), then delete the old file."""
        old_name = company.logo.name if company.logo else None
        company.logo = new_logo
        company.save(update_fields=["logo"])
        if old_name:
            try:
                company.logo.storage.delete(old_name)
            except Exception:  # the change is saved; a left-over file does no harm
                logger.warning("Could not delete old logo %s", old_name, exc_info=True)

    def post(self, request):
        company = request.user.company
        self._set_logo(company, clean_logo(request.FILES.get("logo")))
        return Response({"company_logo": company_logo_url(request, company)})

    def delete(self, request):
        company = request.user.company
        if company.logo:
            self._set_logo(company, None)
        return Response(status=status.HTTP_204_NO_CONTENT)


class CompanyLogoFileView(APIView):
    """
    GET /api/auth/company/logo/<uuid>.png

    The logo picture itself. Public, because the verification page shows it to
    people without an account. It only finds files that are an organisation's
    current logo, so nothing else in the media storage can be reached.
    """
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "company_logo"

    def get(self, request, name):
        company = CompanyProfile.objects.filter(
            logo=f"company_logos/{name}.png"
        ).first()
        not_found = Response(
            {"detail": "Logo not found"}, status=status.HTTP_404_NOT_FOUND
        )
        if company is None:
            return not_found
        try:
            picture = company.logo.open("rb")
        except Exception:  # each storage reports a missing file its own way
            logger.warning("Logo file %s is missing", company.logo.name, exc_info=True)
            return not_found
        response = FileResponse(picture, content_type="image/png")
        # A new logo gets a new address, so browsers may keep this one.
        response["Cache-Control"] = "public, max-age=86400"
        response["X-Content-Type-Options"] = "nosniff"
        return response


class LogoutView(APIView):
    # SessionAuthentication enforces CSRF whenever a session user is present,
    # which blocks logout-CSRF. Anonymous callers are unaffected because no
    # session user is found, so they still get a 200.
    authentication_classes = [SessionAuthentication]
    permission_classes = []

    def post(self, request):
        logout(request)
        return Response(
            {"message": "Logged out successfully"},
            status=status.HTTP_200_OK,
        )


class CSRFView(APIView):
    """
    GET /api/auth/csrf/

    Ensures the ``csrftoken`` cookie is set and returns the token so a
    cross-origin SPA can send it as ``X-CSRFToken`` on unsafe requests.
    """
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        return Response({"csrfToken": get_token(request)})


@method_decorator(csrf_exempt, name="dispatch")
class CompanySignupView(APIView):
    authentication_classes = []
    permission_classes = []
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    throttle_classes = [AnonRateThrottle, ScopedRateThrottle]
    throttle_scope = "signup"

    def post(self, request):
        serializer = CompanySignupSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # Validate uploads before anything is created so a bad file does not
        # leave a half-registered account behind.
        docs = request.FILES.getlist("documents")
        validate_verification_uploads(docs)

        with transaction.atomic():
            user = serializer.save()

            # Attach any verification documents uploaded with the signup
            # (multipart field name: "documents", repeatable)
            for f in docs:
                CompanyVerificationDocument.objects.create(
                    company=user.company, file=f
                )

        # The account exists from here on, so an email failure must not roll it
        # back. The client can retry via the OTP resend endpoint.
        otp_sent = True
        try:
            request_otp(user)
        except OTPDeliveryError:
            otp_sent = False

        message = (
            "Company registered successfully. Please verify the OTP sent to "
            "your email; your organisation will then await verification."
        )
        response_data = {
            "message": message,
            "email": user.email,
            "status": user.company.status,
            "docs_attached": len(docs),
            "email_verified": False,
            "otp_sent": otp_sent,
        }
        if not otp_sent:
            response_data["warning"] = (
                "We could not send the verification email. "
                "Use the resend OTP endpoint to try again."
            )

        return Response(response_data, status=status.HTTP_201_CREATED)


@method_decorator(csrf_exempt, name="dispatch")
class OTPVerifyView(APIView):
    """
    POST /api/auth/otp/verify/
    body: {"email": "company@example.com", "otp": "123456"}

    Confirms the signup email. The organisation still needs admin approval
    before login is allowed.
    """
    authentication_classes = []
    permission_classes = []
    throttle_classes = [AccountScopedRateThrottle, AnonRateThrottle]
    throttle_scope = "otp_verify"

    def post(self, request):
        serializer = OTPVerifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            user = verify_otp(
                email=serializer.validated_data["email"],
                code=serializer.validated_data["otp"],
            )
        except OTPTooManyAttemptsError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        except OTPError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        company = getattr(user, "company", None)
        company_status = company.status if company else None
        can_login = company is None or company_status == CompanyProfile.STATUS_ACTIVE

        if company and company_status == CompanyProfile.STATUS_PENDING:
            message = (
                "Email verified successfully. Your organisation is now "
                "awaiting admin verification."
            )
        elif company and company_status == CompanyProfile.STATUS_SUSPENDED:
            message = (
                "Email verified successfully, but your organisation account "
                "has been suspended."
            )
        else:
            message = "Email verified successfully."

        return Response(
            {
                "message": message,
                "email": user.email,
                "email_verified": True,
                "can_login": can_login,
                "company_status": company_status,
            },
            status=status.HTTP_200_OK,
        )


@method_decorator(csrf_exempt, name="dispatch")
class OTPResendView(APIView):
    """
    POST /api/auth/otp/resend/
    body: {"email": "company@example.com"}

    Sends a fresh OTP. Rate limited by OTP_RESEND_COOLDOWN_SECONDS.
    """
    authentication_classes = []
    permission_classes = []
    throttle_classes = [AccountScopedRateThrottle, AnonRateThrottle]
    throttle_scope = "otp_resend"

    def post(self, request):
        serializer = OTPResendSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data["email"]
        user = User.objects.filter(email__iexact=email).first()

        # Do not reveal whether an email is registered.
        if user is None:
            return Response(
                {
                    "message": (
                        "If that email is registered, a new verification "
                        "code has been sent."
                    )
                },
                status=status.HTTP_200_OK,
            )

        if user.email_verified:
            return Response(
                {"detail": "This email address is already verified."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            otp = request_otp(user)
        except OTPCooldownError as exc:
            return Response(
                {"detail": str(exc), "retry_after": exc.retry_after},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        except OTPDeliveryError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        return Response(
            {
                "message": "A new verification code has been sent.",
                "email": user.email,
                "expires_in": int(
                    (otp.expires_at - now()).total_seconds()
                ),
            },
            status=status.HTTP_200_OK,
        )


# ------------------------------------------------------------------
# Enterprise-admin dashboard APIs
# ------------------------------------------------------------------

def _with_counts(queryset):
    return queryset.annotate(
        templates_count=Count("templates", distinct=True),
        issued_count=Count("documents", distinct=True),
    )


class ActiveEntitiesAPIView(generics.ListAPIView):
    """
    GET /api/auth/admin/entities/

    Directory of all verified organisations (Active Entities screen).
    Query params:
      - search: matches organisation name or user email
      - status: ACTIVE | SUSPENDED | All (default: excludes PENDING)
      - type_or_location: matches entity_type or location
    """
    permission_classes = [IsAdminUser]
    serializer_class = EntitySerializer

    def get_queryset(self):
        qs = _with_counts(
            CompanyProfile.objects.exclude(status=CompanyProfile.STATUS_PENDING)
        ).select_related("user")

        search = self.request.query_params.get("search")
        if search:
            qs = qs.filter(
                Q(organisation_name__icontains=search)
                | Q(user__email__icontains=search)
            )

        status_filter = self.request.query_params.get("status")
        if status_filter and status_filter.lower() != "all":
            qs = qs.filter(status=status_filter.upper())

        type_or_location = self.request.query_params.get("type_or_location")
        if type_or_location:
            qs = qs.filter(
                Q(entity_type__icontains=type_or_location)
                | Q(location__icontains=type_or_location)
            )

        return qs.order_by("-created_at")

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        all_qs = CompanyProfile.objects.exclude(status=CompanyProfile.STATUS_PENDING)
        page = response.data
        response.data = {
            "count": page["count"],
            "next": page["next"],
            "previous": page["previous"],
            "counts": {
                "active": all_qs.filter(status=CompanyProfile.STATUS_ACTIVE).count(),
                "suspended": all_qs.filter(status=CompanyProfile.STATUS_SUSPENDED).count(),
            },
            "entities": page["results"],
        }
        return response


class EntityStatusUpdateAPIView(APIView):
    """
    PATCH /api/auth/admin/entities/<pk>/status/
    body: {"status": "ACTIVE" | "SUSPENDED"}

    Suspend / reactivate an entity (the "Actions" column).
    """
    permission_classes = [IsAdminUser]

    def patch(self, request, pk):
        try:
            company = CompanyProfile.objects.get(pk=pk)
        except CompanyProfile.DoesNotExist:
            return Response({"detail": "Entity not found"}, status=status.HTTP_404_NOT_FOUND)

        new_status = request.data.get("status", "").upper()
        if new_status not in [CompanyProfile.STATUS_ACTIVE, CompanyProfile.STATUS_SUSPENDED]:
            return Response(
                {"detail": "status must be ACTIVE or SUSPENDED"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        company.status = new_status
        company.save(update_fields=["status"])

        return Response(EntitySerializer(_with_counts(
            CompanyProfile.objects.filter(pk=company.pk)
        ).first()).data)


class VerificationQueueAPIView(generics.ListAPIView):
    """
    GET /api/auth/admin/verification-queue/

    Pending entity registrations awaiting manual review.
    Query params: search (name/email/location), type (entity_type)
    """
    permission_classes = [IsAdminUser]
    serializer_class = VerificationQueueSerializer

    def get_queryset(self):
        qs = CompanyProfile.objects.filter(
            status=CompanyProfile.STATUS_PENDING
        ).select_related("user").prefetch_related(
            "verification_documents"
        ).annotate(docs_attached=Count("verification_documents", distinct=True))

        search = self.request.query_params.get("search")
        if search:
            qs = qs.filter(
                Q(organisation_name__icontains=search)
                | Q(user__email__icontains=search)
                | Q(location__icontains=search)
            )

        type_filter = self.request.query_params.get("type")
        if type_filter and type_filter.lower() != "all types":
            qs = qs.filter(entity_type__iexact=type_filter)

        return qs.order_by("created_at")

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        pending_count = CompanyProfile.objects.filter(
            status=CompanyProfile.STATUS_PENDING
        ).count()
        page = response.data
        response.data = {
            "count": page["count"],
            "next": page["next"],
            "previous": page["previous"],
            "pending_count": pending_count,
            "requests": page["results"],
        }
        return response


class VerificationDocumentDownloadAPIView(APIView):
    """Admin-only download of a private verification document."""

    permission_classes = [IsAdminUser]

    def get(self, request, pk):
        try:
            document = CompanyVerificationDocument.objects.get(pk=pk)
        except CompanyVerificationDocument.DoesNotExist:
            return Response(
                {"detail": "Verification document not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not document.file:
            return Response(
                {"detail": "Verification document has no file"},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            file_handle = document.file.open("rb")
        except (FileNotFoundError, OSError):
            return Response(
                {"detail": "Verification document file is missing"},
                status=status.HTTP_404_NOT_FOUND,
            )

        filename = os.path.basename(document.file.name)
        content_type = (
            mimetypes.guess_type(filename)[0] or "application/octet-stream"
        )
        # Always download, never render in the browser: these are untrusted
        # uploads served from the API origin. The sandbox CSP is a second
        # layer in case a browser still tries to display the file.
        response = FileResponse(
            file_handle,
            content_type=content_type,
            as_attachment=True,
            filename=filename,
        )
        response["Content-Security-Policy"] = "sandbox; default-src 'none'"
        response["X-Content-Type-Options"] = "nosniff"
        return response


class VerificationActionAPIView(APIView):
    """
    POST /api/auth/admin/verification-queue/<pk>/action/
    body: {"action": "approve" | "reject", "reason": "optional, required for reject"}
    """
    permission_classes = [IsAdminUser]

    def post(self, request, pk):
        try:
            company = CompanyProfile.objects.get(
                pk=pk, status=CompanyProfile.STATUS_PENDING
            )
        except CompanyProfile.DoesNotExist:
            return Response(
                {"detail": "Pending entity not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = VerificationActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        action = serializer.validated_data["action"]
        reason = serializer.validated_data.get("reason", "")

        if action == "approve":
            company.status = CompanyProfile.STATUS_ACTIVE
            company.verified_at = now()
            company.verified_by = request.user
            company.rejection_reason = ""
            company.save(update_fields=[
                "status", "verified_at", "verified_by", "rejection_reason"
            ])
            message = "Entity approved and activated"
        else:
            company.status = CompanyProfile.STATUS_SUSPENDED
            company.rejection_reason = reason
            company.save(update_fields=["status", "rejection_reason"])
            message = "Entity registration rejected"

        return Response({"message": message, "status": company.status})