"""Email-safe HTML: tables, inline styles, no scripts or external assets.

The offers report lists every offer in the chosen categories, so it can exceed 100 KB, where Gmail
shows only the start behind a "view entire message" link.
"""
import html
from datetime import datetime
from zoneinfo import ZoneInfo

DISCLAIMER = 'Това е автоматично генерирано служебно съобщение и не представлява препоръка за покупка.'
NO_DATA = 'Няма данни'
OFFERS_TITLE = 'eBag оферти – дневен отчет'
FAILURE_TITLE = 'eBag агент: Дневният обход не успя'
SOURCE = 'https://ebag.bg/offers'
UNITS = {'kg': 'кг', 'liter': 'л', 'piece': 'бр'}
AVAILABILITY = {'in_stock': 'В наличност', 'out_of_stock': 'Няма наличност'}
STATUS = {'success': 'Успешен', 'partial': 'Частично успешен', 'failed': 'Неуспешен'}
FONT = 'font-family:Arial,Helvetica,sans-serif'
INK = '#1a1a1a'
HEAD = '#0b5d34'
CELL = f'padding:7px 8px;border-bottom:1px solid #d9d9d9;{FONT};font-size:13px;color:{INK};vertical-align:top'


def esc(value):
    return html.escape('' if value is None else str(value), quote=True)


def number(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v and v not in (float('inf'), float('-inf')) else None


def money(value):
    v = number(value)
    return NO_DATA if v is None else f'{v:.2f}'.replace('.', ',') + ' €'


def discount(p):
    """(percent, absolute). Store's figure first; otherwise computed from valid prices only."""
    new, old = number(p.get('price')), number(p.get('regular_price'))
    valid = old is not None and new is not None and old > 0 and new >= 0 and old > new
    absolute = old - new if valid else None
    shown = number(p.get('displayed_discount'))
    if shown is not None and 0 < shown < 100:
        return shown, absolute
    return ((old - new) / old * 100 if valid else None), absolute


def percent(value):
    return NO_DATA if value is None else f'{value:.0f}%'


def unit_price(p):
    v = number(p.get('normalized_price'))
    return NO_DATA if v is None else money(v) + '/' + UNITS.get(p.get('unit'), p.get('unit') or '?')


def package(p):
    return p.get('original_package_label') or p.get('package') or NO_DATA


def local_time(iso, zone='Europe/Sofia'):
    try:
        return datetime.fromisoformat(iso).astimezone(ZoneInfo(zone)).strftime('%d.%m.%Y %H:%M')
    except (TypeError, ValueError):
        return NO_DATA


def page(title, body):
    return ('<!DOCTYPE html><html lang="bg"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{esc(title)}</title></head>'
            f'<body style="margin:0;padding:0;background:#f2f2f2">'
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f2f2f2"><tr><td align="center" style="padding:12px 6px">'
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:960px;background:#ffffff;border:1px solid #d9d9d9">'
            f'<tr><td style="background:{HEAD};padding:14px 16px;{FONT};font-size:20px;font-weight:bold;color:#ffffff">{esc(title)}</td></tr>'
            f'{body}'
            f'<tr><td style="padding:14px 16px;{FONT};font-size:12px;color:#555555;border-top:1px solid #d9d9d9">{esc(DISCLAIMER)}</td></tr>'
            '</table></td></tr></table></body></html>')


def facts(rows):
    """Two-column label/value table, used by both reports."""
    cells = ''.join(f'<tr><td style="{CELL};font-weight:bold;width:34%;background:#f7f7f7">{esc(k)}</td><td style="{CELL}">{esc(v)}</td></tr>' for k, v in rows)
    return f'<tr><td style="padding:12px 16px"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #d9d9d9">{cells}</table></td></tr>'


def note(text, color='#7a4b00', background='#fff4d6'):
    return f'<tr><td style="padding:0 16px 10px"><div style="padding:9px 11px;background:{background};{FONT};font-size:13px;color:{color}">{esc(text)}</div></td></tr>'


def offer_rows(items, excluded=True):
    """Offers found via /offers only, blacklist removed, biggest discount first."""
    rows = [(p, d) for _, p, d in items if p.get('source') == 'offers' and not (excluded and d.get('excluded'))]
    return sorted(rows, key=lambda x: (discount(x[0])[0] is None, -(discount(x[0])[0] or 0), x[0].get('name') or ''))


def section(p):
    return (p.get('category_path') or 'Други').split('/')[0]


COLUMNS = (('№', 'right'), ('Продукт', 'left'), ('Разфасовка', 'left'), ('Стара цена', 'right'), ('Офертна цена', 'right'),
           ('Отстъпка', 'right'), ('Цена за кг/л', 'right'), ('Наличност', 'left'), ('Връзка', 'left'))


def render_offers(items, meta, order=()):
    """Subject, plain text and HTML for the daily report: every visible offer, by category.

    Nothing is cut off. With over a thousand rows, styling lives on the table and
    in attributes, because every byte in a cell repeats nine times per offer.
    meta: started_at, status, found, processed, skipped, filtered, hidden, deals, warnings.
    Returns None when there is nothing to show: an empty table is never sent.
    """
    rows = offer_rows(items)
    if not rows:
        return None
    groups = {}
    for p, _ in rows:
        groups.setdefault(section(p), []).append(p)
    rank = {name: i for i, name in reversed(list(enumerate(order)))}
    names = sorted(groups, key=lambda name: (rank.get(name, len(rank)), name))
    summary = [('Дата и час на обхода', local_time(meta.get('started_at'))), ('Източник', SOURCE),
               ('Намерени оферти', meta.get('found') if meta.get('found') is not None else NO_DATA),
               ('Успешно обработени', meta.get('processed')), ('Пропуснати артикули', meta.get('skipped', 0)),
               ('Общ статус на обхода', STATUS.get(meta.get('status'), meta.get('status') or NO_DATA)),
               ('Показани оферти', len(rows))]
    if meta.get('filtered'):
        summary.append(('Скрити категории (козметика, аптека, алкохол и др.)', meta['filtered']))
    if meta.get('hidden'):
        summary.append(('Скрити по blacklist', meta['hidden']))
    if meta.get('deals') is not None:
        summary.append(('Реално ниски цени спрямо историята', f"{meta['deals']} (пращат се с отделно писмо)" if meta['deals'] else 'Няма днес'))
    summary.append(('По категории', ', '.join(f'{name} {len(groups[name])}' for name in names)))
    head = ''.join(f'<th align="{a}" nowrap><font color="#ffffff">{esc(t)}</font></th>' for t, a in COLUMNS)
    body, text_rows, n = [], [], 0
    for name in names:
        count = len(groups[name])
        title = f'{name} – {count} {"оферта" if count == 1 else "оферти"}'
        body.append(f'<tr bgcolor="#cfe5d6"><td colspan="{len(COLUMNS)}" style="font-size:16px"><b>{esc(title)}</b></td></tr>')
        text_rows += ['', f'== {title} ==']
        for p in groups[name]:
            n += 1
            pct = percent(discount(p)[0])
            values = (p.get('name') or NO_DATA, package(p), money(p.get('regular_price')), money(p.get('price')), pct, unit_price(p),
                      AVAILABILITY.get(p.get('availability'), NO_DATA))
            v = [esc(x) for x in values]
            stripe = '' if n % 2 else ' bgcolor="#f1f6f2"'
            body.append(f'<tr{stripe}><td align="right">{n}</td><td>{v[0]}</td><td>{v[1]}</td><td align="right" nowrap>{v[2]}</td>'
                        f'<td align="right" nowrap><b>{v[3]}</b></td><td align="right" nowrap><b>{v[4]}</b></td><td align="right" nowrap>{v[5]}</td>'
                        f'<td nowrap>{v[6]}</td><td nowrap><a href="{esc(p["url"])}">Отвори продукта</a></td></tr>\n')
            text_rows.append(f'{n}. {values[0]} | {values[1]} | стара {values[2]} | офертна {values[3]} | отстъпка {values[4]} | {values[5]} | {values[6]}\n   {p["url"]}')
    table = ('<tr><td style="padding:4px 16px 12px"><div style="overflow-x:auto">'
             f'<table width="100%" cellpadding="6" cellspacing="0" style="border-collapse:collapse;min-width:720px;{FONT};font-size:13px;color:{INK}">'
             f'<tr bgcolor="{HEAD}">{head}</tr>{"".join(body)}</table></div></td></tr>')
    markup = page(OFFERS_TITLE, facts(summary) + ''.join(note(w) for w in meta.get('warnings', [])) + table)
    text = [OFFERS_TITLE, ''] + [f'{k}: {v}' for k, v in summary] + [''] + list(meta.get('warnings', [])) + text_rows + ['', DISCLAIMER]
    return OFFERS_TITLE, '\n'.join(text), markup


def render_empty(meta):
    """No offers: a clear diagnostic, never an empty table."""
    rows = [('Дата и час на обхода', local_time(meta.get('started_at'))), ('Източник', SOURCE), ('Намерени оферти', meta.get('found') or 0), ('Скрити категории (козметика, аптека, алкохол и др.)', meta.get('filtered', 0)),
            ('Общ статус на обхода', STATUS.get(meta.get('status'), NO_DATA)),
            ('Какво значи', 'Няма оферти, които да могат да бъдат показани. Това е необичайно и вероятно означава промяна в страницата.'),
            ('Следващо действие', 'Отворете https://ebag.bg/offers в браузър. Ако там има оферти, parser-ът трябва да бъде проверен, после: ebag run --send')]
    subject = OFFERS_TITLE + ': няма оферти'
    return subject, '\n'.join([subject, ''] + [f'{k}: {v}' for k, v in rows] + ['', DISCLAIMER]), page(subject, facts(rows))


def render_failure(title, diag, advice, state='Неуспешен обход'):
    """Failure mail: a small facts table, no traceback."""
    status = diag.get('status')
    rows = [('Статус', state), ('Етап', diag.get('stage') or NO_DATA), ('HTTP статус', status if status else NO_DATA),
            ('URL', diag.get('url') or NO_DATA), ('Опити', diag.get('attempts_text') or diag.get('attempts') or NO_DATA),
            ('Последна грешка', diag.get('error') or NO_DATA), ('Време', local_time(diag.get('ts'))),
            ('Временна ли е', diag.get('transient_text') or NO_DATA), ('Следващо действие', advice)]
    if diag.get('run_id'):
        rows.append(('Run ID за логовете', diag['run_id']))
    return '\n'.join([title, ''] + [f'{k}: {v}' for k, v in rows] + ['', DISCLAIMER]), page(title, facts(rows))
