from rest_framework.permissions import BasePermission

from .models import CompanyProfile


class IsActiveCompany(BasePermission):
    """Authenticated user that owns an ACTIVE company profile.

    Checked on every request (not only at login) so that suspending or
    rejecting an organisation takes effect immediately, even for sessions
    that are already open. Staff/admin accounts have no company profile and
    get a clean 403 instead of a RelatedObjectDoesNotExist 500.
    """

    message = "An active organisation account is required."

    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated):
            return False
        company = getattr(user, "company", None)
        return company is not None and company.status == CompanyProfile.STATUS_ACTIVE