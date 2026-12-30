"""Organisation logo: checks an uploaded image and builds its public address."""
import io
import os
import uuid

from django.conf import settings
from django.core.files.base import ContentFile
from django.urls import reverse
from PIL import Image, ImageOps
from rest_framework.exceptions import APIException

# SVG is left out on purpose: it can contain scripts.
ALLOWED_FORMATS = ("PNG", "JPEG", "WEBP")
# Longest side of the stored logo.
MAX_SIDE = 512
# A small file can unpack to a huge picture; anything larger is refused unopened.
MAX_PIXELS = 25_000_000


class InvalidLogo(APIException):
    """Replies 400 with {"detail": "<reason>"}, which the app shows to the user."""

    status_code = 400
    default_detail = "This file isn't a valid image."
    default_code = "invalid_logo"


def clean_logo(upload):
    """Return the upload as a new PNG file; raises InvalidLogo if it isn't usable.

    Drawing the picture again drops everything that is not image data (hidden
    files, camera location). The uploaded name is never used.
    """
    if upload is None:
        raise InvalidLogo("Send the image in the 'logo' field.")
    max_bytes = settings.COMPANY_LOGO_MAX_BYTES
    if upload.size > max_bytes:
        raise InvalidLogo(f"The logo is larger than {max_bytes / (1024 * 1024):g} MB.")
    try:
        # The content decides the type, not the name or the header the client sent.
        image = Image.open(upload, formats=ALLOWED_FORMATS)
        too_large = image.width * image.height > MAX_PIXELS
        if not too_large:
            # Phone photos carry their rotation separately.
            image = ImageOps.exif_transpose(image).convert("RGBA")
            image.thumbnail((MAX_SIDE, MAX_SIDE))
            output = io.BytesIO()
            image.save(output, format="PNG", optimize=True)
    except Exception as exc:  # Pillow raises many kinds of errors on broken files
        raise InvalidLogo("Use a valid PNG, JPG or WebP image.") from exc
    if too_large:
        raise InvalidLogo("This image has too many pixels. Use a smaller one.")
    return ContentFile(output.getvalue(), name=f"{uuid.uuid4()}.png")


def company_logo_url(request, company):
    """Full public address of the logo, or None without one.

    It points at CompanyLogoFileView and not at the storage: the media folder
    also holds private verification documents and is not public.
    """
    if company is None or not company.logo:
        return None
    name = os.path.splitext(os.path.basename(company.logo.name))[0]
    return request.build_absolute_uri(reverse("company-logo-file", args=[name]))
