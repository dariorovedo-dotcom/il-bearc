#!/usr/bin/env python3
"""
Il Bearč — prepara i dati dei sentieri per la pagina "Mappa sentieri".

Legge un estratto OpenStreetMap (.osm.pbf) già ritagliato su Carnia e
Tarvisiano e scrive, dentro la cartella sentieri/ del sito:

  sentieri/indice.json      elenco di tutti i sentieri per la ricerca, con un
                            tracciato semplificato per disegnarli sulla mappa,
                            più i luoghi (paesi, cime, forcelle, rifugi) da cercare
  sentieri/gpx/<id>.gpx     il tracciato completo di ogni sentiero, da scaricare

Non va lanciato a mano: lo esegue GitHub Actions
(.github/workflows/aggiorna-sentieri.yml) una volta al mese.

Dati: © OpenStreetMap contributors, licenza ODbL (openstreetmap.org/copyright).

Se c'è anche la cartella con il modello del terreno Copernicus (file *_DEM.tif),
per ogni sentiero calcola salita, discesa, quota minima e massima e il tempo
di cammino stimato con la formula DIN 33466 dei club alpini.
Quote: Copernicus WorldDEM-30 © DLR e.V. 2010-2014 e © Airbus Defence and
Space GmbH 2014-2018, forniti nell'ambito di COPERNICUS da Unione Europea ed ESA.

Uso:  python3 scripts/sentieri.py <estratto.osm.pbf> <cartella di uscita> [cartella DEM]
"""
import json
import math
import re
import sys
import traceback
from datetime import date
from pathlib import Path
from xml.sax.saxutils import escape

import osmium

try:                       # servono solo per le quote; senza, il resto funziona
    import numpy as np
    import rasterio
except ImportError:
    np = rasterio = None

# Zona di interesse (lon min, lat min, lon max, lat max): Carnia + Tarvisiano.
# Un sentiero entra nell'elenco se almeno un suo punto cade qui dentro.
BBOX = (12.40, 46.25, 13.75, 46.70)
TIPI = {'hiking', 'foot', 'walking'}
SEMPLIFICA_M = 25        # tolleranza del tracciato semplificato (indice)
SEMPLIFICA_GPX_M = 3     # tolleranza del tracciato GPX (toglie solo i punti superflui)
DIFFICOLTA = {'T', 'E', 'EE', 'EEA', 'EAI'}
# luoghi da cercare per nome: codice corto -> (chiave, valori OSM)
LUOGHI = {
    'p': ('place', {'town', 'village'}),          # paesi
    'f': ('place', {'hamlet'}),                   # frazioni
    'c': ('natural', {'peak'}),                   # cime
    's': ('natural', {'saddle'}),                 # forcelle e passi
    'r': ('tourism', {'alpine_hut'}),             # rifugi
    'b': ('tourism', {'wilderness_hut'}),         # bivacchi, ricoveri, casere aperte
}


def tipo_luogo(tags):
    for codice, (chiave, valori) in LUOGHI.items():
        if tags.get(chiave) in valori:
            return codice
    # casere aperte e ricoveri mappati come "shelter" di tipo capanna
    if tags.get('amenity') == 'shelter' and tags.get('shelter_type') == 'basic_hut':
        return 'b'
    return None


def voce_luogo(nome, lat, lon, codice, ele):
    voce = [re.sub(r'\s+', ' ', nome).strip(), round(lat, 5), round(lon, 5), codice]
    m = re.match(r'^\s*(\d{2,4})(?:[.,]\d+)?\s*(m)?\s*$', ele or '')
    if m:
        voce.append(int(m.group(1)))
    return voce


# ---------------------------------------------------------------- lettura OSM
class Relazioni(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.rel = {}
        self.vie = set()
        self.luoghi = []

    def node(self, n):
        nome = n.tags.get('name')
        if not nome or not n.location.valid():
            return
        lon, lat = n.location.lon, n.location.lat
        if not (BBOX[0] <= lon <= BBOX[2] and BBOX[1] <= lat <= BBOX[3]):
            return
        codice = tipo_luogo(n.tags)
        if codice:
            self.luoghi.append(voce_luogo(nome, lat, lon, codice, n.tags.get('ele')))

    def relation(self, r):
        t = r.tags
        if t.get('type') != 'route' or t.get('route') not in TIPI:
            return
        if t.get('state') in ('proposed', 'disused', 'abandoned'):
            return
        vie = [m.ref for m in r.members if m.type == 'w']
        if not vie:
            return
        self.rel[r.id] = {'tags': {k: v for k, v in t}, 'vie': vie}
        self.vie.update(vie)


class Vie(osmium.SimpleHandler):
    def __init__(self, servono):
        super().__init__()
        self.servono = servono
        self.geo = {}
        self.luoghi = []      # rifugi e ricoveri disegnati come edificio (area)

    def way(self, w):
        if w.id not in self.servono:
            nome = w.tags.get('name')
            codice = tipo_luogo(w.tags) if nome else None
            if codice in ('r', 'b'):
                pts = [(n.location.lon, n.location.lat) for n in w.nodes if n.location.valid()]
                if pts:
                    lon = sum(p[0] for p in pts) / len(pts)
                    lat = sum(p[1] for p in pts) / len(pts)
                    if BBOX[0] <= lon <= BBOX[2] and BBOX[1] <= lat <= BBOX[3]:
                        self.luoghi.append(voce_luogo(nome, lat, lon, codice, w.tags.get('ele')))
            return
        pts = []
        for n in w.nodes:
            if n.location.valid():
                pts.append((round(n.location.lon, 6), round(n.location.lat, 6)))
        if len(pts) >= 2:
            self.geo[w.id] = pts


# ---------------------------------------------------------------- geometria
def dist_m(a, b):
    """Distanza in metri tra due punti (lon, lat)."""
    R = 6371000.0
    la1, la2 = math.radians(a[1]), math.radians(b[1])
    dla = la2 - la1
    dlo = math.radians(b[0] - a[0])
    h = math.sin(dla / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin(dlo / 2) ** 2
    return 2 * R * math.asin(min(1.0, math.sqrt(h)))


def semplifica(pts, toll_m):
    """Douglas-Peucker in metri (proiezione locale), iterativo."""
    if len(pts) < 3:
        return list(pts)
    lat0 = math.radians(pts[0][1])
    kx, ky = 111320.0 * math.cos(lat0), 110540.0
    xy = [(p[0] * kx, p[1] * ky) for p in pts]
    tieni = [False] * len(pts)
    tieni[0] = tieni[-1] = True
    pila = [(0, len(pts) - 1)]
    while pila:
        i, j = pila.pop()
        (x1, y1), (x2, y2) = xy[i], xy[j]
        dx, dy = x2 - x1, y2 - y1
        L = math.hypot(dx, dy)
        dmax, kmax = 0.0, -1
        for k in range(i + 1, j):
            x0, y0 = xy[k]
            d = abs(dy * x0 - dx * y0 + x2 * y1 - y2 * x1) / L if L else math.hypot(x0 - x1, y0 - y1)
            if d > dmax:
                dmax, kmax = d, k
        if dmax > toll_m and kmax > 0:
            tieni[kmax] = True
            pila.append((i, kmax))
            pila.append((kmax, j))
    return [p for p, t in zip(pts, tieni) if t]


def concatena(tratti):
    """Unisce le vie di un sentiero in linee continue, collegando gli estremi uguali."""
    linee = []
    resto = [list(t) for t in tratti]
    while resto:
        linea = resto.pop(0)
        cambiato = True
        while cambiato:
            cambiato = False
            for i, t in enumerate(resto):
                if t[0] == linea[-1]:
                    linea += t[1:]
                elif t[-1] == linea[-1]:
                    linea += t[::-1][1:]
                elif t[-1] == linea[0]:
                    linea = t[:-1] + linea
                elif t[0] == linea[0]:
                    linea = t[::-1][:-1] + linea
                else:
                    continue
                resto.pop(i)
                cambiato = True
                break
        linee.append(linea)
    return linee


def polyline(pts):
    """Codifica 'encoded polyline' (precisione 1e-5): compatta e facile da leggere in JS."""
    out, plat, plon = [], 0, 0
    for lon, lat in pts:
        ilat, ilon = int(round(lat * 1e5)), int(round(lon * 1e5))
        for v in (ilat - plat, ilon - plon):
            v = ~(v << 1) if v < 0 else (v << 1)
            while v >= 0x20:
                out.append(chr((0x20 | (v & 0x1f)) + 63))
                v >>= 5
            out.append(chr(v + 63))
        plat, plon = ilat, ilon
    return ''.join(out)


def dentro(p):
    return BBOX[0] <= p[0] <= BBOX[2] and BBOX[1] <= p[1] <= BBOX[3]


# ---------------------------------------------------------------- quote
PASSO_M = 25          # distanza tra due punti in cui leggo la quota
MEDIA_PUNTI = 5       # media mobile (~125 m) per togliere il "rumore" di alberi ed edifici
SOGLIA_M = 10         # un dislivello conta solo se supera 10 m (isteresi)


class Terreno:
    """Legge le quote dai file Copernicus GLO-30 (GeoTIFF in gradi, ~30 m)."""
    def __init__(self, cartella):
        self.tile = []
        for f in sorted(Path(cartella).glob('*_DEM.tif')):
            with rasterio.open(f) as r:
                a = r.read(1).astype('float32')
                if r.nodata is not None:
                    a[a == r.nodata] = np.nan
                self.tile.append((r.bounds, r.transform, a))
        if not self.tile:
            raise RuntimeError(f'Nessun file *_DEM.tif in {cartella}')
        print(f'Modello del terreno: {len(self.tile)} file')

    def quota(self, lon, lat):
        for b, t, a in self.tile:
            if b.left <= lon < b.right and b.bottom < lat <= b.top:
                # coordinate pixel (centro pixel) e interpolazione bilineare
                x = (lon - t.c) / t.a - 0.5
                y = (lat - t.f) / t.e - 0.5
                x0, y0 = int(math.floor(x)), int(math.floor(y))
                x0 = min(max(x0, 0), a.shape[1] - 2)
                y0 = min(max(y0, 0), a.shape[0] - 2)
                dx, dy = min(max(x - x0, 0), 1), min(max(y - y0, 0), 1)
                q = (a[y0, x0] * (1 - dx) * (1 - dy) + a[y0, x0 + 1] * dx * (1 - dy) +
                     a[y0 + 1, x0] * (1 - dx) * dy + a[y0 + 1, x0 + 1] * dx * dy)
                return None if q != q else float(q)
        return None


def ricampiona(linea, passo):
    """Punti ogni `passo` metri lungo la linea (più il primo e l'ultimo)."""
    out = [linea[0]]
    fatto, prossimo = 0.0, passo
    for a, b in zip(linea, linea[1:]):
        d = dist_m(a, b)
        while d > 0 and fatto + d >= prossimo:
            f = (prossimo - fatto) / d
            out.append((a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f))
            prossimo += passo
        fatto += d
    if out[-1] != linea[-1]:
        out.append(linea[-1])
    return out


def profilo(linea, terreno):
    pts = ricampiona(linea, PASSO_M)
    z = [terreno.quota(p[0], p[1]) for p in pts]
    z = [v for v in z if v is not None]
    if len(z) < 2:
        return None
    k = MEDIA_PUNTI // 2
    liscio = [sum(z[max(0, i - k):i + k + 1]) / len(z[max(0, i - k):i + k + 1]) for i in range(len(z))]
    su = giu = 0.0
    rif = liscio[0]
    for v in liscio[1:]:
        if v - rif >= SOGLIA_M:
            su += v - rif
            rif = v
        elif rif - v >= SOGLIA_M:
            giu += rif - v
            rif = v
    # l'ultimo tratto sotto soglia
    if liscio[-1] > rif:
        su += liscio[-1] - rif
    else:
        giu += rif - liscio[-1]
    return {'su': su, 'giu': giu, 'min': min(z), 'max': max(z), 'z0': liscio[0], 'z1': liscio[-1]}


def minuti_din(km, su, giu):
    """DIN 33466: 4 km/h in piano, 300 m/h in salita, 500 m/h in discesa;
    il tempo minore si dimezza e si somma al maggiore."""
    h = km / 4
    v = su / 300 + giu / 500
    return (max(h, v) + min(h, v) / 2) * 60


def quota_dichiarata(testo):
    m = re.search(r'quota\s*(\d[\d.]*)\s*m', testo or '', re.I) or re.search(r'\((\d{3,4})\s*m\)', testo or '')
    return int(m.group(1).replace('.', '')) if m else None


def calcola_quote(voce, linee, terreno):
    prof = [p for p in (profilo(l, terreno) for l in linee) if p]
    if not prof:
        return
    su = sum(p['su'] for p in prof)
    giu = sum(p['giu'] for p in prof)
    # verso del sentiero: se partenza/arrivo riportano la quota, controllo che
    # il tracciato vada da "da" ad "a"; altrimenti scambio salita e discesa
    if len(prof) == 1:
        qa, qb = quota_dichiarata(voce.get('da')), quota_dichiarata(voce.get('a'))
        p = prof[0]
        if qa is not None and qb is not None and qa != qb:
            dritto = abs(p['z0'] - qa) + abs(p['z1'] - qb)
            rovescio = abs(p['z0'] - qb) + abs(p['z1'] - qa)
            if rovescio < dritto:
                su, giu = giu, su
    voce['su'] = int(round(su / 10) * 10)
    voce['giu'] = int(round(giu / 10) * 10)
    voce['qmin'] = int(round(min(p['min'] for p in prof)))
    voce['qmax'] = int(round(max(p['max'] for p in prof)))
    voce['t'] = int(round(minuti_din(voce['km'], su, giu) / 5) * 5) or 5
    voce['tr'] = int(round(minuti_din(voce['km'], giu, su) / 5) * 5) or 5


# ---------------------------------------------------------------- uscita
def pulisci(s):
    return re.sub(r'\s+', ' ', (s or '')).strip()


def gpx(nome, desc, linee, rel_id):
    seg = []
    for l in linee:
        pts = ''.join(f'<trkpt lat="{p[1]:.6f}" lon="{p[0]:.6f}"/>' for p in l)
        seg.append(f'<trkseg>{pts}</trkseg>')
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<gpx version="1.1" creator="Il Bearc - www.ilbearc.com" '
            'xmlns="http://www.topografix.com/GPX/1/1">\n'
            f'<metadata><name>{escape(nome)}</name>'
            f'<desc>{escape(desc)}</desc>'
            '<copyright author="OpenStreetMap contributors"><license>https://opendatacommons.org/licenses/odbl/</license></copyright>'
            f'<link href="https://www.openstreetmap.org/relation/{rel_id}"><text>OpenStreetMap</text></link>'
            '</metadata>\n'
            f'<trk><name>{escape(nome)}</name>{"".join(seg)}</trk>\n</gpx>\n')


def main(pbf, uscita, dem=None):
    uscita = Path(uscita)
    terreno = None
    if dem:
        if not rasterio:
            print('ATTENZIONE: numpy/rasterio non installati, salto le quote.')
        else:
            try:
                terreno = Terreno(dem)
            except Exception:
                traceback.print_exc()
                print('ATTENZIONE: modello del terreno non leggibile, salto le quote.')
    errori_quote = 0
    cartella_gpx = uscita / 'gpx'
    cartella_gpx.mkdir(parents=True, exist_ok=True)

    rh = Relazioni()
    rh.apply_file(pbf)
    vh = Vie(rh.vie)
    vh.apply_file(pbf, locations=True, idx='flex_mem')
    print(f'Relazioni sentiero trovate: {len(rh.rel)}; vie con geometria: {len(vh.geo)}')

    sentieri, scritti = [], set()
    for rid, r in rh.rel.items():
        t = r['tags']
        tratti = [vh.geo[w] for w in r['vie'] if w in vh.geo]
        if not tratti or not any(dentro(p) for tr in tratti for p in tr):
            continue
        ref = pulisci(t.get('ref'))
        nome = pulisci(t.get('name'))
        if not ref and not nome:
            continue
        linee = concatena(tratti)
        km = sum(dist_m(a, b) for l in linee for a, b in zip(l, l[1:])) / 1000
        if km < 0.2:
            continue
        tutti = [p for l in linee for p in l]
        bbox = [min(p[0] for p in tutti), min(p[1] for p in tutti),
                max(p[0] for p in tutti), max(p[1] for p in tutti)]
        diff = pulisci(t.get('cai_scale')).upper()
        voce = {
            'id': rid,
            'ref': ref,
            'nome': nome,
            'da': pulisci(t.get('from')),
            'a': pulisci(t.get('to')),
            'rete': pulisci(t.get('operator') or t.get('network')),
            'diff': diff if diff in DIFFICOLTA else '',
            'km': round(km, 1),
            'bbox': [round(v, 5) for v in bbox],
            'g': [polyline(semplifica(l, SEMPLIFICA_M)) for l in linee],
        }
        voce = {k: v for k, v in voce.items() if v not in ('', None, [])}
        if terreno:
            try:
                calcola_quote(voce, linee, terreno)
            except Exception:
                errori_quote += 1
                if errori_quote <= 3:
                    traceback.print_exc()
                for k in ('su', 'giu', 'qmin', 'qmax', 't', 'tr'):
                    voce.pop(k, None)
        sentieri.append(voce)

        titolo = ' — '.join(x for x in (f'CAI {ref}' if ref and ref[0].isdigit() else ref, nome) if x)
        desc = ' → '.join(x for x in (voce.get('da'), voce.get('a')) if x)
        testo = gpx(titolo or str(rid), desc, [semplifica(l, SEMPLIFICA_GPX_M) for l in linee], rid)
        f = cartella_gpx / f'{rid}.gpx'
        if not f.exists() or f.read_text(encoding='utf-8') != testo:
            f.write_text(testo, encoding='utf-8')
        scritti.add(f.name)

    # tolgo i GPX di sentieri che non esistono più
    for f in cartella_gpx.glob('*.gpx'):
        if f.name not in scritti:
            f.unlink()

    def ordine(v):
        m = re.match(r'(\d+)(.*)', v.get('ref', ''))
        return (0, int(m.group(1)), m.group(2)) if m else (1, 0, (v.get('ref') or v.get('nome', '')).lower())
    sentieri.sort(key=ordine)

    # luoghi: tolgo i doppioni (stesso nome e tipo a meno di ~300 m)
    luoghi, visti = [], {}
    for v in sorted(rh.luoghi + vh.luoghi, key=lambda v: (v[3], v[0])):
        k = (v[0].lower(), v[3])
        if any(abs(v[1] - a) < 0.003 and abs(v[2] - b) < 0.004 for a, b in visti.get(k, [])):
            continue
        visti.setdefault(k, []).append((v[1], v[2]))
        luoghi.append(v)

    indice = {
        'aggiornato': date.today().isoformat(),
        'fonte': '© OpenStreetMap contributors (ODbL)',
        'zona': BBOX,
        'quote': ('Copernicus WorldDEM-30 © DLR e.V. 2010-2014 e © Airbus Defence and Space GmbH 2014-2018, '
                  'COPERNICUS (UE ed ESA)') if terreno else '',
        'sentieri': sentieri,
        'luoghi': luoghi,
    }
    (uscita / 'indice.json').write_text(
        json.dumps(indice, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    print(f'Sentieri scritti: {len(sentieri)} (con difficoltà: {sum(1 for s in sentieri if "diff" in s)}, '
          f'con numero: {sum(1 for s in sentieri if "ref" in s)})')
    if errori_quote:
        print(f'ATTENZIONE: quote non calcolate per {errori_quote} sentieri.')
    print(f'Luoghi: {len(luoghi)}; con quote: {sum(1 for s in sentieri if "su" in s)}')
    print(f'indice.json: {(uscita / "indice.json").stat().st_size // 1024} KB')
    if len(sentieri) < 20:
        # protezione: se i dati scaricati sono vuoti o rotti non sovrascrivo il sito
        raise SystemExit('Troppo pochi sentieri: probabile errore nei dati, interrompo.')
    return 0


if __name__ == '__main__':
    if len(sys.argv) not in (3, 4):
        sys.exit(__doc__)
    sys.exit(main(*sys.argv[1:]))
