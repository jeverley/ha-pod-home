"""Constants for the podpoint-mobile-api client itself - no Home Assistant dependency."""

from __future__ import annotations

from datetime import timedelta

# Auth (Firebase Identity Toolkit)
# Identifies the Firebase project ("opencharge-mobile-app-e376b") - not a secret credential,
# Firebase Web API keys are safe to ship client-side.
FIREBASE_API_KEY = "AIzaSyDmwzY9NKXxEmqvwiGrp4TLGy7dJ0G2XiM"
FIREBASE_SIGN_IN_URL = "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword"
FIREBASE_EMAIL_LINK_SIGN_IN_URL = (
    "https://identitytoolkit.googleapis.com/v1/accounts:signInWithEmailLink"
)
FIREBASE_MFA_START_URL = "https://identitytoolkit.googleapis.com/v2/accounts/mfaSignIn:start"
FIREBASE_MFA_FINALIZE_URL = "https://identitytoolkit.googleapis.com/v2/accounts/mfaSignIn:finalize"
FIREBASE_REFRESH_URL = "https://securetoken.googleapis.com/v1/token"
# Refresh proactively this long before the token's reported expiry.
TOKEN_REFRESH_MARGIN = timedelta(minutes=5)

# Total time allowed for any single HTTP request, including reading the response.
REQUEST_TIMEOUT_SECONDS = 30

# mobile-api.pod-point.com
MOBILE_API_BASE_URL = "https://mobile-api.pod-point.com"
# mobile-api refuses a sign-in link request without this app name header.
MOBILE_API_APP_NAME = "Pod"
