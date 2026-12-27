from django import forms
from django.utils.translation import gettext

from games.models import Color, Variant


class VariantForm(forms.Form):
    variant = forms.ChoiceField(choices=Variant.choices, initial=Variant.STANDARD)
    chess960_number = forms.IntegerField(required=False, min_value=0, max_value=959,
                                         help_text="Leave empty for a random starting position.")

    def clean(self):
        data = super().clean()
        if data.get("variant") != Variant.CHESS960:
            data["chess960_number"] = None
        return data


class SoloGameForm(VariantForm):
    perspective = forms.ChoiceField(choices=Color.choices, initial=Color.WHITE)


class ChallengeForm(VariantForm):
    email = forms.EmailField()

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user

    def clean_email(self) -> str:
        email = self.cleaned_data["email"]
        if email.lower() == self.user.email.lower():
            raise forms.ValidationError(gettext("games.challenge.error.own_email"))
        return email
