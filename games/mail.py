from django.conf import settings
from django.core.mail import send_mail
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.formats import date_format
from django.utils.translation import gettext

from accounts.mail import public_url
from accounts.names import display_name
from games.models import DrawOffer, Game, Invitation


def send_invitation(invitation: Invitation, fallback_url: str) -> None:
    """
    Invites somebody in the language of the challenger, because we don't know theirs.
    """
    challenger = display_name(invitation.created_by.get_username())
    path = reverse("games:invitation", kwargs={"pk": invitation.pk})
    body = gettext("games.mail.invitation.body") % {
        "username": challenger,
        "variant": gettext("games.solo.chess960") if invitation.is_chess960 else gettext("games.variant.standard"),
        "url": public_url(path, fallback_url),
    }
    send_mail(
        subject=gettext("games.mail.invitation.subject") % {"username": challenger},
        message=body + "\n\n" + gettext("accounts.mail.closing") + "\n",
        from_email=None,
        recipient_list=[invitation.email],
    )


def send_reminder(game: Game) -> None:
    """
    Tells the player to move that time is running out. There is no request here to take a language or an address from:
    the language is the one the player last used, and without a PUBLIC_URL the email goes without a link.
    """
    player = game.player(game.turn)
    with translation.override(player.language or settings.LANGUAGE_CODE):
        values = {"username": display_name(game.opponent(player).get_username()), "number": game.number}
        parts = [gettext("games.mail.reminder.body") % {
            **values,
            "player": display_name(player.get_username()),
            "time_left": game.time_left,
            "deadline": date_format(game.deadline.astimezone(timezone.get_default_timezone()), "DATETIME_FORMAT"),
        }]
        if settings.PUBLIC_URL:
            parts.append(public_url(reverse("games:game", kwargs={"pk": game.pk}), ""))
        parts.append(gettext("accounts.mail.closing"))
        send_mail(
            subject=gettext("games.mail.reminder.subject") % values,
            message="\n\n".join(parts) + "\n",
            from_email=None,
            recipient_list=[player.email],
        )


def send_draw_rejected(offer: DrawOffer) -> None:
    """
    Tells the player who offered a draw that the opponent wants to play on, in the language the player last used.
    """
    player, game = offer.offered_by, offer.game
    with translation.override(player.language or settings.LANGUAGE_CODE):
        values = {"username": display_name(game.opponent(player).get_username()), "number": game.number}
        parts = [gettext("games.mail.draw_rejected.body") % {**values, "player": display_name(player.get_username())}]
        if settings.PUBLIC_URL:
            parts.append(public_url(reverse("games:game", kwargs={"pk": game.pk}), ""))
        parts.append(gettext("accounts.mail.closing"))
        send_mail(
            subject=gettext("games.mail.draw_rejected.subject") % values,
            message="\n\n".join(parts) + "\n",
            from_email=None,
            recipient_list=[player.email],
        )
