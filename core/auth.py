from core.config import APP_ACCESS_PIN, USER_CREDENTIALS, log_dispatch_action


def authenticate_user(username, password):
    u_clean = str(username).strip()
    p_clean = str(password).strip()

    if u_clean in USER_CREDENTIALS:
        expected_pass = USER_CREDENTIALS[u_clean]["password"]
        if expected_pass and p_clean == str(expected_pass).strip():
            log_dispatch_action(
                f"User '{u_clean}' signed into Command Center workspace.",
                username=u_clean,
            )
            return (
                True,
                USER_CREDENTIALS[u_clean]["role"],
                USER_CREDENTIALS[u_clean]["name"],
            )
    return False, None, None


def verify_access_pin(pin_input: str) -> bool:
    if not APP_ACCESS_PIN:
        return True
    return str(pin_input).strip() == APP_ACCESS_PIN
