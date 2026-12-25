from django.contrib import admin

from games.models import Game, Move


class MoveInline(admin.TabularInline):
    model = Move
    fields = ("ply", "san", "uci", "played_by", "played_at", "analysis")
    readonly_fields = fields
    extra = 0
    can_delete = False


@admin.register(Game)
class GameAdmin(admin.ModelAdmin):
    list_display = ("id", "white", "black", "variant", "chess960_number", "status", "result", "termination",
                    "updated_at")
    list_filter = ("status", "variant", "termination")
    search_fields = ("white__username", "black__username")
    raw_id_fields = ("white", "black", "created_by")
    inlines = [MoveInline]
