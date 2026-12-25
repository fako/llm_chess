from django import forms

from games.models import Color, Variant


class SoloGameForm(forms.Form):
    variant = forms.ChoiceField(choices=Variant.choices, initial=Variant.STANDARD)
    perspective = forms.ChoiceField(choices=Color.choices, initial=Color.WHITE)
    chess960_number = forms.IntegerField(required=False, min_value=0, max_value=959,
                                         help_text="Leave empty for a random starting position.")

    def clean(self):
        data = super().clean()
        if data.get("variant") != Variant.CHESS960:
            data["chess960_number"] = None
        return data
