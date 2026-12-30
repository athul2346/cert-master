from django.contrib.auth import authenticate
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.urls import reverse
from rest_framework import serializers
from django.contrib.auth import get_user_model
from .company_logo import company_logo_url
from .models import CompanyProfile, CompanyVerificationDocument


class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True)

    def validate(self, attrs):
        email = attrs.get("email")
        password = attrs.get("password")

        user = authenticate(
            request=self.context.get("request"),
            email=email,
            password=password,
        )

        if not user:
            raise serializers.ValidationError("Invalid email or password")

        if not user.is_active:
            raise serializers.ValidationError("User account is disabled")

        if not user.email_verified:
            raise serializers.ValidationError(
                "Please verify your email address before logging in."
            )

        company = getattr(user, "company", None)
        if company is not None and company.status != CompanyProfile.STATUS_ACTIVE:
            if company.status == CompanyProfile.STATUS_PENDING:
                raise serializers.ValidationError(
                    "Your organisation is still pending verification."
                )
            elif company.status == CompanyProfile.STATUS_SUSPENDED:
                raise serializers.ValidationError(
                    "Your organisation account has been suspended."
                )
            else:
                raise serializers.ValidationError(
                    "Your organisation account is not active."
                )

        attrs["user"] = user
        return attrs


User = get_user_model()


def profile_details(request, user):
    """The signed-in user and their organisation, as shown on the Profile page.

    Sent with the login reply and by GET /api/auth/me/.
    """
    company = getattr(user, "company", None)
    return {
        "user": {
            "email": user.email,
            "role": "Admin" if (user.is_staff or user.is_superuser) else "Company",
            "date_joined": user.created_at,
        },
        "organisation": {
            "organisation_name": company.organisation_name,
            "company_url": company.website_url or company.company_url,
            "country": company.country,
            "location": company.location,
            "cin_number": company.cin_number,
            "entity_type": company.entity_type,
            "classification": company.classification,
            "verification_status": company.status,
            "company_logo": company_logo_url(request, company),
        } if company else None,
    }


class CompanySignupSerializer(serializers.Serializer):
    # Login info
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, min_length=8)

    # Company info
    organisation_name = serializers.CharField(max_length=255)
    classification = serializers.ChoiceField(
        choices=CompanyProfile.CLASSIFICATION_CHOICES
    )
    country = serializers.CharField(max_length=100)
    website_url = serializers.URLField(required=False, allow_null=True)
    cin_number = serializers.CharField(max_length=50)
    entity_type = serializers.CharField(max_length=100, required=False, allow_blank=True)
    location = serializers.CharField(max_length=255, required=False, allow_blank=True)
    company_url = serializers.URLField(required=True, allow_null=False, allow_blank=True)

    def validate_email(self, value):
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError("Email already exists")
        return value

    def validate(self, attrs):
        # Run AUTH_PASSWORD_VALIDATORS (length, common, numeric-only,
        # similarity to the email). A transient User gives the similarity
        # validator something to compare against.
        candidate = User(email=attrs.get("email", ""))
        try:
            validate_password(attrs["password"], user=candidate)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"password": list(exc.messages)})
        return attrs

    def validate_cin_number(self, value):
        if CompanyProfile.objects.filter(cin_number=value).exists():
            raise serializers.ValidationError("CIN already exists")
        return value

    def create(self, validated_data):
        # 1. Create User (auth) - email stays unverified until the OTP is confirmed
        user = User.objects.create_user(
            email=validated_data["email"],
            password=validated_data["password"],
            email_verified=False,
        )

        # 2. Create Company Profile - starts PENDING, awaiting admin verification
        CompanyProfile.objects.create(
            user=user,
            organisation_name=validated_data["organisation_name"],
            classification=validated_data["classification"],
            country=validated_data["country"],
            website_url=validated_data.get("website_url"),
            cin_number=validated_data["cin_number"],
            entity_type=validated_data.get("entity_type", ""),
            location=validated_data.get("location", ""),
            company_url=validated_data.get("company_url", ""),
            status=CompanyProfile.STATUS_PENDING,
        )

        return user


class CompanyVerificationDocumentSerializer(serializers.ModelSerializer):
    file = serializers.SerializerMethodField()

    class Meta:
        model = CompanyVerificationDocument
        fields = ["id", "file", "uploaded_at"]

    def get_file(self, obj):
        if not obj.file:
            return None

        # Verification documents are private KYC material. Never expose a
        # direct public storage URL (local or Supabase); always point at the
        # authenticated admin-only download endpoint.
        path = reverse("verification-document-download", args=[obj.pk])
        request = self.context.get("request")
        if request is not None:
            return request.build_absolute_uri(path)
        return path


class EntitySerializer(serializers.ModelSerializer):
    """Row shape for the 'Active Entities' admin directory."""
    email = serializers.EmailField(source="user.email", read_only=True)
    templates_count = serializers.IntegerField(read_only=True)
    issued_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = CompanyProfile
        fields = [
            "id",
            "organisation_name",
            "short_code",
            "email",
            "status",
            "entity_type",
            "location",
            "templates_count",
            "issued_count",
            "created_at",
        ]


class VerificationQueueSerializer(serializers.ModelSerializer):
    """Row shape for the 'Verification Queue' admin screen."""
    email = serializers.EmailField(source="user.email", read_only=True)
    # Whether the organisation's signup OTP has been confirmed. Reviewers need
    # this to know if the address on the request is actually reachable/owned.
    email_verified = serializers.BooleanField(
        source="user.email_verified", read_only=True
    )
    docs_attached = serializers.IntegerField(read_only=True)
    documents = CompanyVerificationDocumentSerializer(
        source="verification_documents", many=True, read_only=True
    )
    submitted_at = serializers.DateTimeField(source="created_at", read_only=True)

    class Meta:
        model = CompanyProfile
        fields = [
            "id",
            "organisation_name",
            "email",
            "email_verified",
            "status",
            "entity_type",
            "location",
            "submitted_at",
            "docs_attached",
            "documents",
        ]


class VerificationActionSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=["approve", "reject"])
    reason = serializers.CharField(required=False, allow_blank=True)


class OTPVerifySerializer(serializers.Serializer):
    email = serializers.EmailField()
    otp = serializers.CharField(min_length=4, max_length=10, trim_whitespace=True)

    def validate_otp(self, value):
        value = value.strip()
        if not value.isdigit():
            raise serializers.ValidationError("OTP must contain digits only.")
        return value


class OTPResendSerializer(serializers.Serializer):
    email = serializers.EmailField()