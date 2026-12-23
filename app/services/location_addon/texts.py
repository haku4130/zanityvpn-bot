"""Тексты опции «Премиум-локация».

Ключи лежат в слое форка (app/localization/fork/*.json); здесь русские значения по
умолчанию — на случай выключенной темы или языка без файла форка.
"""

import math
import re

from app.localization.emoji_catalog import CATALOG
from app.localization.fork_text import has_fork_text


_MARKER_RE = re.compile(r'\{e:([^}]*)\}')


def _plain(value: str) -> str:
    """Маркеры {e:name} → обычный символ: без темы кастомные эмодзи и иконки кнопок не работают."""
    return _MARKER_RE.sub(lambda m: CATALOG[m.group(1)].fallback if m.group(1) in CATALOG else '', value)


DEFAULTS: dict[str, str] = {
    'FORK_LOCADDON_BUTTON': '💎 Премиум-локация',
    'FORK_LOCADDON_INTRO': '<b>💎 Премиум-локация</b>\n\nДополнительная локация на отдельном узле со своим пакетом трафика.\n\n{e:money_bag} <b>{price}</b> за {period} · {gb} ГБ',
    'FORK_LOCADDON_DETAILS': '<b>💎 Премиум-локация: подробнее</b>\n\nОтдельная локация на выделенном узле со своим лимитом трафика. Остальные локации работают без изменений.\n\n{e:hourglass} ГБ действуют в течение периода опции\n{e:hourglass} Если подписка закончится, опция встанет на паузу: дни и ГБ сохранятся до продления',
    'FORK_LOCADDON_STATUS': '<b>💎 Премиум-локация</b>\n\n{state}\n{e:chart} Израсходовано <b>{used}</b> из {limit}\n{e:hourglass} Действует до {end_date}\n{e:refresh} Автопродление: {autopay}',
    'FORK_LOCADDON_STATE_ACTIVE': '{e:check} Опция включена',
    'FORK_LOCADDON_STATE_LIMITED': '{e:no_entry} ГБ закончились: локация отключена до докупки или нового периода',
    'FORK_LOCADDON_AUTOPAY_ON': 'включено, {price} с баланса',
    'FORK_LOCADDON_AUTOPAY_OFF': 'выключено',
    'FORK_LOCADDON_CONFIRM': '<b>💎 Подключить премиум-локацию?</b>\n\n{e:money_bag} С баланса спишется <b>{price}</b>: {period}, {gb} ГБ.',
    'FORK_LOCADDON_DETAILS_BUTTON': '{e:info} Подробнее',
    'FORK_LOCADDON_BUY_BUTTON': '{e:cart} Подключить за {price}',
    'FORK_LOCADDON_SUB_LINE': '💎 Премиум-локация: <b>{used}</b> из {limit} до {end_date}',
    'FORK_LOCADDON_SUB_LINE_LIMITED': '💎 Премиум-локация: ГБ закончились, действует до {end_date}',
    'FORK_LOCADDON_TOPUP_CONFIRM': '<b>💎 Докупить {gb} ГБ?</b>\n\n{e:money_bag} С баланса спишется <b>{price}</b>. ГБ добавятся к текущему периоду опции до {end_date}.',
    'FORK_LOCADDON_PAY_BUTTON': '{e:check} Оплатить {price}',
    'FORK_LOCADDON_TOPUP_BUTTON': '{e:chart_up} +{gb} ГБ за {price}',
    'FORK_LOCADDON_AUTOPAY_ENABLE_BUTTON': '{e:refresh} Включить автопродление',
    'FORK_LOCADDON_AUTOPAY_DISABLE_BUTTON': '{e:cross} Выключить автопродление',
    'FORK_LOCADDON_BOUGHT': '{e:check} <b>Премиум-локация подключена</b>\n\nОбновите подписку: появится локация «💎 Премиум». В вашем распоряжении {gb} ГБ до {end_date}.',
    'FORK_LOCADDON_AUTO_BOUGHT': '{e:check} <b>Баланс пополнен: премиум-локация подключена</b>\n\nСписано {price}. Обновите подписку: появится локация «💎 Премиум». В вашем распоряжении {gb} ГБ до {end_date}.',
    'FORK_LOCADDON_AUTO_TOPUP': '{e:check} <b>Баланс пополнен: добавлено {gb} ГБ</b>\n\nСписано {price}. Осталось <b>{left}</b> до {end_date}.',
    'FORK_LOCADDON_TOPUP_DONE': '{e:check} Добавлено {gb} ГБ. Осталось <b>{left}</b>.',
    'FORK_LOCADDON_NOT_ELIGIBLE': '{e:warning} Опция подключается только к активной платной подписке.',
    'FORK_LOCADDON_UNAVAILABLE': '{e:warning} Опция сейчас недоступна.',
    'FORK_LOCADDON_INSUFFICIENT': '{e:warning} Не хватает {missing}. Пополните баланс и вернитесь к опции.',
    'FORK_LOCADDON_WARN': '{e:bell} <b>Премиум-локация:</b> израсходовано {used} из {limit}. Когда ГБ закончатся, локация «💎 Премиум» отключится.',
    'FORK_LOCADDON_LIMITED': '{e:no_entry} <b>ГБ премиум-локации закончились.</b> Локация «💎 Премиум» отключена, остальные работают как обычно. Докупите {gb} ГБ за {price}, чтобы вернуть её.',
    'FORK_LOCADDON_RENEWED': '{e:refresh} <b>Премиум-локация продлена</b> до {end_date}: списано {price}, снова {gb} ГБ.',
    'FORK_LOCADDON_EXPIRED': '{e:hourglass} <b>Срок премиум-локации закончился.</b> Локация «💎 Премиум» отключена. Подключить снова можно в разделе подписки.',
    'FORK_LOCADDON_REMIND': '{e:alarm} <b>Премиум-локация</b> закончится {end_date}. {hint}',
    'FORK_LOCADDON_REMIND_TOPUP': 'Для автопродления пополните баланс на {missing}.',
    'FORK_LOCADDON_REMIND_NO_AUTOPAY': 'Автопродление выключено: включите его или подключите опцию заново после окончания.',
    'FORK_LOCADDON_OPEN_BUTTON': '💎 Открыть опцию',
    'FORK_LOCADDON_BACK_TO_ADDON_BUTTON': '⬅️ Вернуться к опции',
    'FORK_LOCADDON_SUB_ENDS_FIRST': '{e:warning} Подписка действует до {date}, а опция — {period}. Когда подписка закончится, опция встанет на паузу и продолжится с остатком после продления.',
    'FORK_LOCADDON_PAUSED': '{e:hourglass} <b>Подписка неактивна — премиум-локация на паузе.</b> Сохранено {days} и {left}: опция продолжится сразу, как подписка снова заработает.',
    'FORK_LOCADDON_RESUMED': '{e:check} <b>Премиум-локация снова работает</b> до {end_date}. Осталось {left}.',
    'FORK_LOCADDON_EXTEND_SUB_BUTTON': '{e:refresh} Продлить подписку',
    'FORK_LOCADDON_STATUS_PAUSED': '<b>💎 Премиум-локация</b>\n\n{e:hourglass} Опция на паузе: подписка неактивна.\nСохранено <b>{days}</b> и <b>{left}</b> — продолжится сразу после продления подписки.\n{e:refresh} Автопродление: {autopay}',
    'FORK_LOCADDON_SUB_LINE_PAUSED': '💎 Премиум-локация: на паузе, сохранено {days} и {left}',
    'FORK_LOCADDON_TOPUP_CONFIRM_PAUSED': '<b>💎 Докупить {gb} ГБ?</b>\n\n{e:money_bag} С баланса спишется <b>{price}</b>. Опция на паузе: ГБ добавятся к сохранённому остатку.',
    'FORK_LOCADDON_DAYS': '{n} дн.',
}


def locaddon_text(texts, key: str, **values) -> str:
    template = texts.get(key, DEFAULTS[key]) if has_fork_text(texts, key) else _plain(DEFAULTS[key])
    if not values:
        return template
    for name, value in values.items():
        template = template.replace('{' + name + '}', str(value))
    return template


def days_text(texts, seconds: int) -> str:
    """Остаток срока в днях с округлением вверх: «11 дн.»."""
    return locaddon_text(texts, 'FORK_LOCADDON_DAYS', n=max(1, math.ceil(int(seconds) / 86400)))
