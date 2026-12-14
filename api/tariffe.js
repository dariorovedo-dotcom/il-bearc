// ─────────────────────────────────────────────────────────────────────────────
// IL BEARČ — Salvataggio tariffe (Vercel Serverless Function)
// ─────────────────────────────────────────────────────────────────────────────
// Riceve le tariffe dalla pagina /gestione-tariffe.html, controlla la password
// e salva il file tariffe.json nel repository GitHub. Vercel ripubblica il sito
// da solo entro circa un minuto.
//
// Endpoint: POST /api/tariffe
// Body atteso: { "password": "...", "tariffe": [ { "dal": "AAAA-MM-GG", "al": "AAAA-MM-GG", "prezzo": 110 }, ... ] }
//
// Variabili d'ambiente da impostare su Vercel (Settings → Environment Variables):
//   ADMIN_PASSWORD  → la password della pagina di gestione (sceglila tu, lunga)
//   GITHUB_TOKEN    → token GitHub "fine-grained" con accesso SOLO al repository
//                     il-bearc e permesso "Contents: Read and write"
// Né la password né il token sono mai visibili nel browser.
// ─────────────────────────────────────────────────────────────────────────────

import crypto from 'node:crypto';

const REPO = 'dariorovedo-dotcom/il-bearc';
const BRANCH = 'main';
const FILE = 'tariffe.json';

// Limite tentativi: max 5 password sbagliate ogni 15 minuti per indirizzo IP
const tentativi = new Map();
const FINESTRA_MS = 15 * 60 * 1000;
const MAX_ERRORI = 5;

function bloccato(ip) {
  const t = tentativi.get(ip);
  if (!t) return false;
  if (Date.now() - t.inizio > FINESTRA_MS) { tentativi.delete(ip); return false; }
  return t.errori >= MAX_ERRORI;
}
function segnaErrore(ip) {
  const t = tentativi.get(ip);
  if (!t || Date.now() - t.inizio > FINESTRA_MS) tentativi.set(ip, { inizio: Date.now(), errori: 1 });
  else t.errori++;
}

// Confronto della password a tempo costante
function passwordOk(inserita, attesa) {
  const a = crypto.createHash('sha256').update(String(inserita)).digest();
  const b = crypto.createHash('sha256').update(String(attesa)).digest();
  return crypto.timingSafeEqual(a, b);
}

function dataValida(s) {
  if (typeof s !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(s)) return false;
  const d = new Date(s + 'T12:00:00Z');
  return !isNaN(d) && d.toISOString().slice(0, 10) === s;
}

// Controlla e ordina le tariffe; restituisce { tariffe } oppure { errore }
function valida(lista) {
  if (!Array.isArray(lista) || lista.length < 1) return { errore: 'Inserisci almeno un periodo.' };
  if (lista.length > 60) return { errore: 'Troppi periodi (massimo 60).' };
  const pulite = [];
  for (const [i, t] of lista.entries()) {
    const n = i + 1;
    if (!t || !dataValida(t.dal) || !dataValida(t.al)) return { errore: `Riga ${n}: date non valide.` };
    if (t.al < t.dal) return { errore: `Riga ${n}: la data "al" è prima della data "dal".` };
    const prezzo = Number(t.prezzo);
    if (!Number.isInteger(prezzo) || prezzo < 1 || prezzo > 5000) return { errore: `Riga ${n}: il prezzo deve essere un numero intero tra 1 e 5000.` };
    pulite.push({ dal: t.dal, al: t.al, prezzo });
  }
  pulite.sort((a, b) => a.dal.localeCompare(b.dal));
  for (let i = 1; i < pulite.length; i++) {
    if (pulite[i].dal <= pulite[i - 1].al) {
      return { errore: `I periodi ${pulite[i - 1].dal} → ${pulite[i - 1].al} e ${pulite[i].dal} → ${pulite[i].al} si sovrappongono.` };
    }
  }
  return { tariffe: pulite };
}

export default async function handler(req, res) {
  const origin = req.headers.origin || '';
  const allowedOrigins = [
    'https://www.ilbearc.com',
    'https://ilbearc.com',
    'https://il-bearc.vercel.app'
  ];
  if (allowedOrigins.includes(origin)) res.setHeader('Access-Control-Allow-Origin', origin);
  res.setHeader('Access-Control-Allow-Methods', 'POST, OPTIONS');
  res.setHeader('Access-Control-Allow-Headers', 'Content-Type');
  res.setHeader('Cache-Control', 'no-store');

  if (req.method === 'OPTIONS') return res.status(200).end();
  if (req.method !== 'POST') return res.status(405).json({ errore: 'Metodo non consentito.' });

  const password = process.env.ADMIN_PASSWORD;
  const token = process.env.GITHUB_TOKEN;
  if (!password || password.length < 10 || !token) {
    return res.status(500).json({ errore: 'Servizio non configurato: mancano ADMIN_PASSWORD (almeno 10 caratteri) o GITHUB_TOKEN su Vercel.' });
  }

  const ip = req.headers['x-forwarded-for']?.split(',')[0].trim() || req.headers['x-real-ip'] || 'sconosciuto';
  if (bloccato(ip)) return res.status(429).json({ errore: 'Troppi tentativi sbagliati. Riprova tra 15 minuti.' });

  const body = req.body || {};
  if (!passwordOk(body.password || '', password)) {
    segnaErrore(ip);
    return res.status(401).json({ errore: 'Password errata.' });
  }

  const { tariffe, errore } = valida(body.tariffe);
  if (errore) return res.status(400).json({ errore });

  const oggi = new Date().toISOString().slice(0, 10);
  const contenuto = JSON.stringify({ aggiornato: oggi, tariffe }, null, 2) + '\n';

  const api = `https://api.github.com/repos/${REPO}/contents/${FILE}`;
  const headers = {
    'Authorization': `Bearer ${token}`,
    'Accept': 'application/vnd.github+json',
    'X-GitHub-Api-Version': '2022-11-28',
    'User-Agent': 'il-bearc-tariffe'
  };

  try {
    // Serve lo "sha" della versione attuale per poterla sostituire
    let sha;
    const attuale = await fetch(`${api}?ref=${BRANCH}`, { headers });
    if (attuale.ok) sha = (await attuale.json()).sha;
    else if (attuale.status !== 404) return res.status(502).json({ errore: `GitHub non risponde correttamente (${attuale.status}). Controlla il GITHUB_TOKEN.` });

    const salva = await fetch(api, {
      method: 'PUT',
      headers: { ...headers, 'Content-Type': 'application/json' },
      body: JSON.stringify({
        message: '💶 Aggiorna tariffe [gestione-tariffe]',
        content: Buffer.from(contenuto, 'utf8').toString('base64'),
        branch: BRANCH,
        ...(sha ? { sha } : {})
      })
    });
    if (!salva.ok) {
      return res.status(502).json({ errore: `Salvataggio su GitHub non riuscito (${salva.status}). Controlla che il GITHUB_TOKEN abbia il permesso "Contents: Read and write".` });
    }
    return res.status(200).json({ ok: true, tariffe, aggiornato: oggi });
  } catch (e) {
    return res.status(500).json({ errore: 'Errore di collegamento con GitHub. Riprova tra poco.' });
  }
}
