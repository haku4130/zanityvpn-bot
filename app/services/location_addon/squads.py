"""Сквады платных опций в запросах к панели.

Сквады опций хранятся в ``subscriptions.addon_squads``, а не в ``connected_squads``:
восемь мест переписывают ``connected_squads`` из тарифа, и опция пропала бы при
ближайшем продлении. В панель уходят обе группы, обратно из панели — только тарифная.
"""

from collections.abc import Iterable

from app.config import settings


def addon_squads(subscription) -> list[str]:
    return [str(s) for s in (getattr(subscription, 'addon_squads', None) or []) if s]


def with_addon_squads(squads: Iterable[str] | None, subscription) -> list[str]:
    """Тарифные сквады + сквады опций, без повторов и с сохранением порядка."""
    return list(dict.fromkeys([*(squads or []), *addon_squads(subscription)]))


def without_addon_squads(squads: Iterable[str] | None, subscription) -> list[str]:
    """Сквады из панели без сквадов опций: им не место в ``connected_squads``."""
    drop = set(addon_squads(subscription))
    if settings.LOCATION_ADDON_SQUAD_UUID:
        drop.add(settings.LOCATION_ADDON_SQUAD_UUID)
    return [s for s in (squads or []) if s not in drop]
