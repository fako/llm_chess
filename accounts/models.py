from uuid import uuid4

from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    email_opt_in = models.BooleanField(
        default=False,
        db_default=False,  # lets code from before this field create users while a deploy is underway
        help_text="The user wants promotional emails: send them only to these users. "
                  "Emails the account needs, like email verification and password resets, always go out.",
    )
    language = models.CharField(
        max_length=10,
        blank=True,
        default="",
        db_default="",
        help_text="The language the user last played a game in, for emails that no request of the user leads to.",
    )
