#!/usr/bin/env python3
"""
Il Bearč — genera le versioni EN e DE della home page, leggibili da Google.

Pagine gestite (vedi PAGINE): la home (index.html, dizionari i18n/en.json e de.json)
la pagina Trekking (trekking.html, dizionari i18n/trekking.en.json e trekking.de.json)
la pagina Cucina (cucina.html, dizionari i18n/cucina.en.json e cucina.de.json)
e la Mappa sentieri (mappa-sentieri.html, dizionari i18n/mappa-sentieri.en.json e .de.json).
Per ognuna scrive la versione /en/ e /de/ con i testi già tradotti dentro la pagina.

Non va lanciato a mano: lo esegue GitHub Actions (.github/workflows/genera-lingue.yml)
ogni volta che cambiano index.html o i dizionari. Le pagine EN/DE quindi non si
modificano mai direttamente: si modificano index.html e i dizionari.

Solo libreria standard di Python, nessuna dipendenza.
"""
import json
import re
import sys
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SITE = 'https://www.ilbearc.com'
LANGS = {
    'en': {'locale': 'en_GB'},
    'de': {'locale': 'de_DE'},
}

# pagina italiana -> prefisso dei suoi dizionari in i18n/
PAGINE = {
    'index.html': '',
    'trekking.html': 'trekking.',
    'cucina.html': 'cucina.',
    'mappa-sentieri.html': 'mappa-sentieri.',
}

SKIP = ('/', '#', 'http:', 'https:', 'mailto:', 'tel:', 'data:', 'javascript:')


def assoluti(html):
    """Rende assoluti i link relativi a file (trekking.html -> /trekking.html)."""
    def fix(m):
        val = m.group(2)
        if val.startswith(SKIP) or not re.search(r'\.(html|jpe?g|png|webp|svg|pdf)$', val):
            return m.group(0)
        return f'{m.group(1)}="/{val}"'
    return re.sub(r'\b(href|src)="([^"]+)"', fix, html)


def attr_escape(v):
    return escape(re.sub(r'<[^>]+>', '', v), quote=True)


def sostituisci_testi(html, d, errori):
    """Sostituisce il contenuto di ogni elemento con data-i18n="chiave"."""
    start_re = re.compile(r'<([a-zA-Z][a-zA-Z0-9]*)\b[^>]*?\bdata-i18n="([^"]+)"[^>]*>')
    zone = []   # (inizio contenuto, fine contenuto, chiave)
    for m in start_re.finditer(html):
        tag, key = m.group(1).lower(), m.group(2)
        pos, depth = m.end(), 1
        tag_re = re.compile(r'<(/?)' + tag + r'\b[^>]*>', re.I)
        for t in tag_re.finditer(html, pos):
            if t.group(0).endswith('/>'):
                continue
            depth += -1 if t.group(1) else 1
            if depth == 0:
                zone.append((m.end(), t.start(), key))
                break
        else:
            errori.append(f'tag di chiusura non trovato per data-i18n="{key}"')
    # Se un elemento tradotto ne contiene un altro, basta sostituire quello esterno
    zone.sort()
    esterne = []
    for z in zone:
        if esterne and z[0] < esterne[-1][1]:
            continue
        esterne.append(z)
    mancanti = 0
    for a, b, key in reversed(esterne):
        if key in d:
            html = html[:a] + assoluti(d[key]) + html[b:]
        else:
            mancanti += 1
    return html, len(esterne), mancanti


def sostituisci_attributi(html, d):
    """alt e aria-label con data-i18n-alt / data-i18n-aria."""
    for marker, attr in (('data-i18n-alt', 'alt'), ('data-i18n-aria', 'aria-label')):
        def fix(m):
            tag = m.group(0)
            key = re.search(marker + r'="([^"]+)"', tag).group(1)
            if key not in d:
                return tag
            return re.sub(r'\b' + attr + r'="[^"]*"', f'{attr}="{attr_escape(d[key])}"', tag, count=1)
        html = re.sub(r'<[^>]*\b' + marker + r'="[^"]+"[^>]*>', fix, html)
    return html


def sostituisci_head(html, d, lang, cfg, pagina):
    url = f'{SITE}/{lang}/' + ('' if pagina == 'index.html' else pagina)
    title = re.sub(r'<[^>]+>', '', d.get('head.title1', ''))
    desc = d.get('head.metadesc', '')

    def meta(pattern, value, obbligatorio=False):
        nonlocal html
        new, n = re.subn(pattern, lambda m: m.group(1) + attr_escape(value) + m.group(2), html, count=1)
        if n != 1 and obbligatorio:
            raise SystemExit(f'Intestazione non trovata: {pattern}')
        html = new

    html = re.sub(r'<html lang="it" data-bearc-static="it">',
                  f'<html lang="{lang}" data-bearc-static="{lang}">', html, count=1)
    if desc:
        meta(r'(<meta name="description" content=")[^"]*(">)', desc)
        meta(r'(<meta property="og:description" content=")[^"]*(">)', desc)
    if title:
        meta(r'(<meta property="og:title" content=")[^"]*(">)', title)
        meta(r'(<meta name="twitter:title" content=")[^"]*(">)', title)
    meta(r'(<meta property="og:url" content=")[^"]*(">)', url)
    meta(r'(<meta property="og:locale" content=")[^"]*(">)', cfg['locale'])
    meta(r'(<link rel="canonical" href=")[^"]*(">)', url, obbligatorio=True)
    avviso = ('<!-- ⚠️ PAGINA GENERATA AUTOMATICAMENTE da scripts/genera-lingue.py: '
              'non modificarla, modifica ' + pagina + ' o i18n/' + PAGINE[pagina] + lang + '.json -->\n')
    html = re.sub(r'(<!DOCTYPE html>\r?\n?)', r'\1' + avviso.replace('\\', '\\\\'), html, count=1, flags=re.I)
    return html


def link_lingua(html, lang):
    """I link alle pagine che hanno una versione tradotta puntano a quella della stessa lingua.
    I link del selettore lingua (quelli con hreflang) restano come sono."""
    def fix_tag(m):
        tag = m.group(0)
        if 'hreflang=' in tag:
            return tag
        tag = re.sub(r'href="/(#[^"]*)?"', lambda x: f'href="/{lang}/{x.group(1) or ""}"', tag)
        for pagina in PAGINE:
            if pagina != 'index.html':
                tag = re.sub(r'href="/' + re.escape(pagina) + r'([?#][^"]*)?"',
                             lambda x: f'href="/{lang}/{pagina}{x.group(1) or ""}"', tag)
        return tag
    return re.sub(r'<a\b[^>]*>', fix_tag, html)


def main():
    for pagina, prefisso in PAGINE.items():
        raw = (ROOT / pagina).read_bytes().decode('utf-8')
        crlf = '\r\n' in raw
        src = raw.replace('\r\n', '\n')
        if 'data-bearc-static="it"' not in src:
            # pagina non ancora predisposta per le lingue: niente da generare (nessun errore)
            print(f'{pagina}: manca data-bearc-static="it", salto.')
            continue
        for lang, cfg in LANGS.items():
            dpath = ROOT / 'i18n' / f'{prefisso}{lang}.json'
            if not dpath.exists():
                print(f'{pagina}: dizionario {dpath.name} mancante, salto {lang}.')
                continue
            d = json.loads(dpath.read_text(encoding='utf-8'))
            errori = []
            html, n, mancanti = sostituisci_testi(src, d, errori)
            if errori:
                raise SystemExit(f'[{lang}] {pagina}: ' + '; '.join(errori))
            html = sostituisci_attributi(html, d)
            html = sostituisci_head(html, d, lang, cfg, pagina)
            html = link_lingua(html, lang)
            out = ROOT / lang / pagina
            out.parent.mkdir(exist_ok=True)
            out.write_bytes((html.replace('\n', '\r\n') if crlf else html).encode('utf-8'))
            print(f'[{lang}] {out.relative_to(ROOT)}: {n} blocchi tradotti, {mancanti} senza traduzione (restano in italiano)')
    return 0


if __name__ == '__main__':
    sys.exit(main())

