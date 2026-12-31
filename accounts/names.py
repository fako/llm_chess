def display_name(username: str) -> str:
    """
    How usernames appear on pages and in emails: with a capital, keeping the rest as people typed it. A username that
    is an email address stays as it is.
    """
    if "@" in username:
        return username
    return username[:1].upper() + username[1:]
