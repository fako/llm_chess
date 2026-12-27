"""
Challenging a friend by email. Accepting an invitation starts the game (see play.py).
"""
from enum import Enum
from smtplib import SMTPException

from django.contrib.auth import get_user_model
from django.db import transaction

from games import mail, play
from games.models import Game, Invitation, Variant


MAX_OPEN_INVITATIONS = 10  # per user, so nobody can use the site to send heaps of email


class Refusal(Enum):
    ALREADY_INVITED = "already_invited"
    TOO_MANY = "too_many"
    NOT_SENT = "not_sent"


def invite(user, email: str, fallback_url: str, variant: str = Variant.STANDARD,
           chess960_number: int | None = None) -> Refusal | None:
    """
    Emails an invitation, or tells why that's not possible. Whether the address has an account stays unknown to the user.
    """
    try:
        with transaction.atomic():
            # Locks the user, so sending a form twice doesn't send two emails
            get_user_model().objects.select_for_update().get(pk=user.pk)
            invitations = Invitation.objects.open().filter(created_by=user)
            if invitations.filter(email__iexact=email).exists():
                return Refusal.ALREADY_INVITED
            if invitations.count() >= MAX_OPEN_INVITATIONS:
                return Refusal.TOO_MANY
            invitation = Invitation.objects.create(created_by=user, email=email, variant=variant,
                                                   chess960_number=chess960_number)
            mail.send_invitation(invitation, fallback_url)
    except (SMTPException, OSError):
        return Refusal.NOT_SENT  # the invitation is rolled back, so the user can try again
    return None


@transaction.atomic
def accept(invitation: Invitation, user) -> Game | None:
    """
    Starts the game of an invitation, unless the invitation lapsed, was used already or is the user's own.
    """
    locked = Invitation.objects.select_for_update().get(pk=invitation.pk)
    if not locked.is_open or locked.created_by_id == user.pk:
        return None
    locked.game = play.start_friend_game(locked.created_by, user, locked.variant, locked.chess960_number)
    locked.save(update_fields=["game"])
    return locked.game
