from django.contrib import admin

from games.models import Game, Invitation, Move


class MoveInline(admin.TabularInline):
    model = Move
    fields = ("ply", "san", "uci", "played_by", "played_at", "analysis")
    readonly_fields = fields
    extra = 0
    can_delete = False


@admin.register(Game)
class GameAdmin(admin.ModelAdmin):
    list_display = ("id", "white", "black", "number", "variant", "chess960_number", "status", "result", "termination",
                    "deadline", "updated_at")
    list_filter = ("status", "variant", "termination")
    search_fields = ("white__username", "black__username")
    raw_id_fields = ("white", "black", "created_by")
    inlines = [MoveInline]


@admin.register(Invitation)
class InvitationAdmin(admin.ModelAdmin):
    list_display = ("created_by", "email", "variant", "chess960_number", "game", "created_at")
    list_filter = ("variant",)
    search_fields = ("created_by__username", "email")
    raw_id_fields = ("created_by", "game")
