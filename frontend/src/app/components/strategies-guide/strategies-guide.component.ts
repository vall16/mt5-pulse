import { Component } from '@angular/core';
import { CommonModule } from '@angular/common';

interface StrategyInfo {
  name: string;
  title: string;
  description: string;
  symbols: string[];
  timeframe: string;
  polling: string;
  slRange: string;
  tpRange: string;
  bestSession: string;
  riskLevel: 'Basso' | 'Medio' | 'Alto';
  frequency: string;
  tags: string[];
  tips: string[];
}

@Component({
  selector: 'app-strategies-guide',
  standalone: true,
  imports: [CommonModule],
  templateUrl: './strategies-guide.component.html',
  styleUrls: ['./strategies-guide.component.css']
})
export class StrategiesGuideComponent {
  strategies: StrategyInfo[] = [
    {
      name: 'SUPER',
      title: 'SUPER — Multi-Timeframe Trend',
      description: 'Trend-following su 3 timeframe: entry su M1 (EMA9/21 + MACD), conferma HMA su M5, trend macro EMA50 su M15. Include regime filter (ATR percentile) e spike protection. SL/TP dinamici basati su ATR M5, scalati per regime (TREND: 2×/3×, NORMAL: 1.5×/2.2×).',
      symbols: ['XAUUSD', 'EURUSD', 'GBPUSD'],
      timeframe: 'M1 + M5 + M15',
      polling: '30-60 sec',
      slRange: '500-2000 (dinamico ATR)',
      tpRange: '600-3000 (dinamico ATR)',
      bestSession: 'London + New York (08:00-16:00 UTC)',
      riskLevel: 'Medio',
      frequency: '2-5 trade/giorno',
      tags: ['Trend', 'Multi-TF', 'Momentum', 'Regime Filter'],
      tips: [
        'News Filter attivo: trading sospeso ±30 min da NFP/CPI/FOMC automaticamente',
        'Funziona meglio in sessione London/NY dove la volatilità è sufficiente',
        'In sessione asiatica tende a stare in hold (corretto)',
        'Se il mercato è in range stretto, non darà segnali per ore — è normale'
      ]
    },
    {
      name: 'SUPER_ADAPTIVE',
      title: 'SUPER ADAPTIVE — Parametri dinamici',
      description: 'Nuovo segnale derivato da SUPER (SUPER non viene modificato). Parametri JSON per-trader, matrice sessione × regime, score continuo che modula gate/size/SL-TP, isteresi, scadenza del segnale, volatility targeting e sizing con rischio. Indicatori condivisi tra live e backtest.',
      symbols: ['XAUUSD'],
      timeframe: 'M1 + M5 + M15',
      polling: '30-60 sec',
      slRange: '500-2000 (dinamico ATR + volatilità)',
      tpRange: '600-3000 (dinamico ATR + volatilità)',
      bestSession: 'Londra / New York (RANGE e NEWS bloccati)',
      riskLevel: 'Medio',
      frequency: '1-4 trade/giorno',
      tags: ['Adaptive', 'Multi-TF', 'Score', 'Hysteresis', 'Risk Sizing'],
      tips: [
        'I parametri si salvano nel trader come JSON: chiavi sconosciute e valori fuori intervallo vengono scartati',
        'L’AdaptiveAgent viene avviato automaticamente e modula SL/TP entro guardrail',
        'In RANGE la soglia sale e il lotto si dimezza; in NEWS non si entra',
        'Il supervisore può proporre nuovi parametri con azione APPLY_PARAMS'
      ]
    },
    {
      name: 'SUPER_DM',
      title: 'SUPER DM — Decision Model',
      description: 'SUPER + modello di scoring multi-fattore (momentum, trend, volatilità, RSI). Ogni segnale SUPER viene valutato con un punteggio 0-1; il trade parte solo se score ≥ 0.65. Filtra i segnali deboli che passano la logica booleana base.',
      symbols: ['XAUUSD', 'EURUSD', 'GBPUSD'],
      timeframe: 'M1 + M5 + M15',
      polling: '30-60 sec',
      slRange: '500-2000 (dinamico ATR)',
      tpRange: '600-3000 (dinamico ATR)',
      bestSession: 'London + New York (08:00-16:00 UTC)',
      riskLevel: 'Medio',
      frequency: '1-3 trade/giorno (più selettivo di SUPER)',
      tags: ['Trend', 'Multi-TF', 'Decision Model', 'Scoring', 'Selettivo'],
      tips: [
        'Più selettivo di SUPER: molti segnali SUPER vengono scartati per score < 0.65',
        'Win rate atteso superiore a SUPER, ma meno trade totali',
        'I 4 fattori (momentum, trend, volatilità, RSI) sono pesati in modo uguale',
        'Ideale per confrontare con SUPER in backtest e vedere il trade-off trade-count vs win-rate'
      ]
    },
    {
      name: 'SUPER_PRO',
      title: 'SUPER PRO — Versione Strutturata',
      description: 'Stessa logica di SUPER con filtri M5/M15 più restrittivi. Meno trade ma di qualità superiore. Ideale per chi preferisce few-and-far-over.',
      symbols: ['XAUUSD', 'EURUSD'],
      timeframe: 'M1 + M5 + M15',
      polling: '30-60 sec',
      slRange: '500-2000 (dinamico ATR)',
      tpRange: '600-3000 (dinamico ATR)',
      bestSession: 'London + New York (08:00-16:00 UTC)',
      riskLevel: 'Medio',
      frequency: '1-3 trade/giorno',
      tags: ['Trend', 'Multi-TF', 'Selettivo'],
      tips: [
        'Più selettivo di SUPER: aspetta più conferme prima di entrare',
        'Win rate leggermente superiore, ma meno opportunità',
        'Ottimo come "secondo parere" alongside SUPER'
      ]
    },
    {
      name: 'SUPER_LIVE',
      title: 'SUPER LIVE — Production Tuned',
      description: 'Variante di SUPER ottimizzata per il trading live. Stessa logica multi-timeframe con parametri tarati per ridurre i falsi segnali in condizioni reali (spread, slippage).',
      symbols: ['XAUUSD', 'EURUSD', 'GBPUSD'],
      timeframe: 'M1 + M5 + M15',
      polling: '30-60 sec',
      slRange: '500-2000 (dinamico ATR)',
      tpRange: '600-3000 (dinamico ATR)',
      bestSession: 'London + New York (08:00-16:00 UTC)',
      riskLevel: 'Medio',
      frequency: '2-4 trade/giorno',
      tags: ['Trend', 'Multi-TF', 'Live'],
      tips: [
        'Usa questa variante per il trading live reale',
        'Parametri leggermente più conservativi rispetto a SUPER'
      ]
    },
    {
      name: 'LONDON_BREAKOUT',
      title: 'London Breakout — Range Asiatico',
      description: 'Tradà il breakout del range asiatico (00:00-07:00 UTC) all\'apertura di Londra. Entry su M5 quando il prezzo chiude fuori dal range con volume > 1.5× media. SL al centro del range, TP 1.5× altezza range. Max 1 trade/giorno.',
      symbols: ['XAUUSD', 'EURUSD', 'GBPUSD', 'USDJPY'],
      timeframe: 'M5',
      polling: '60 sec',
      slRange: '200-1500 (distanza dal centro range)',
      tpRange: '300-3000 (1.5× altezza range)',
      bestSession: 'Solo 07:00-11:00 UTC (apertura Londra)',
      riskLevel: 'Medio',
      frequency: 'Max 1 trade/giorno',
      tags: ['Breakout', 'Time-based', 'One-shot', 'Volume'],
      tips: [
        'Funziona meglio quando il range asiatico è stretto (< 200 punti su gold)',
        'News Filter: nei giorni di NFP/FOMC il trading è bloccato automaticamente ±30 min',
        'Complementare a SUPER: LB tradà la mattina, SUPER può tradare tutto il giorno',
        'Se il prezzo torna dentro il range dopo il breakout, il SL al centro ti protegge',
        'Non forzare: se non c\'è breakout nelle prime 2 ore, il giorno è "no trade"'
      ]
    },
    {
      name: 'MSFT',
      title: 'MSFT — US Tech Session',
      description: 'Strategia dedicata a Microsoft. Entry su M5 con EMA cross + HMA slope + trend macro M15. Solo durante la sessione di mercato USA (09:30-16:00 ET). Include spike protection (3× ATR) e volume filter (1.2×). Time-based exit dopo 30 min.',
      symbols: ['MSFT', 'MSFT.NAS'],
      timeframe: 'M5 + M15',
      polling: '30-60 sec',
      slRange: '150-600 (dinamico ATR)',
      tpRange: '250-1000 (dinamico ATR)',
      bestSession: 'Solo 09:30-16:00 America/New_York',
      riskLevel: 'Medio',
      frequency: '1-3 trade/giorno (solo in sessione USA)',
      tags: ['US Stocks', 'Session Filter', 'Trend', 'Time Exit'],
      tips: [
        'Non darà MAI segnale fuori dalla sessione USA — è by design',
        'I primi 30 min dopo l\'apertura (09:30-10:00 ET) sono i più volatili',
        'Il time exit (30 min) evita di tenere posizioni in sideways',
        'News Filter: earnings MSFT e dati USA bloccano il trading automaticamente'
      ]
    },
    {
      name: 'NVDA',
      title: 'NVDA — US Tech Volatile',
      description: 'Strategia dedicata a NVIDIA su M15. Trend following con EMA + RSI + volume. Solo durante la sessione USA. SL/TP più ampi rispetto a MSFT data la maggiore volatilità. Spike protection 3× ATR M15.',
      symbols: ['NVDA', 'NVDA.NAS'],
      timeframe: 'M15',
      polling: '60 sec',
      slRange: '200-1500 (dinamico ATR)',
      tpRange: '400-3000 (dinamico ATR)',
      bestSession: 'Solo 09:30-16:00 America/New_York',
      riskLevel: 'Alto',
      frequency: '1-2 trade/giorno (solo in sessione USA)',
      tags: ['US Stocks', 'Volatile', 'Session Filter', 'Trend'],
      tips: [
        'NVDA è molto più volatile di MSFT: SL/TP devono essere ampi',
        'Non usare lot alti: un movimento del 5% su NVDA è normale',
        'Il time frame M15 filtra il noise di M1/M5',
        'News Filter: earnings NVDA e giorni di Fed bloccano il trading automaticamente'
      ]
    },
    {
      name: 'ICHIMOKU',
      title: 'Ichimoku Cloud — Multi-TF',
      description: 'Strategia basata sull\'Ichimoku Kinko Hyo su 4 timeframe (M1/M5/M15/H1). Entry su kumo breakout + Tenkan/Kijun cross. Adatta a mercati con trend chiaro e persistente.',
      symbols: ['XAUUSD', 'EURUSD', 'GBPUSD'],
      timeframe: 'M1 + M5 + M15 + H1',
      polling: '60 sec',
      slRange: '100-500',
      tpRange: '200-1000',
      bestSession: 'London + New York',
      riskLevel: 'Medio',
      frequency: '1-3 trade/giorno',
      tags: ['Ichimoku', 'Multi-TF', 'Trend', 'Cloud'],
      tips: [
        'Funziona meglio quando il prezzo è fuori dal kumo (trend chiaro)',
        'In range (prezzo dentro il kumo) tende a dare segnali falsi',
        'Il componente H1 dà il contesto macro: se H1 è in range, evita'
      ]
    },
    {
      name: 'EURUSD_NOHOLD',
      title: 'EURUSD NoHold — Intraday',
      description: 'Strategia intraday dedicata a EURUSD su M5. Breakout con EMA + RSI. Flat prima della chiusura del mercato (no overnight hold). Minimizza il rischio di gap notturni.',
      symbols: ['EURUSD'],
      timeframe: 'M5',
      polling: '30-60 sec',
      slRange: '30-200',
      tpRange: '60-400',
      bestSession: 'London + New York (08:00-16:00 UTC)',
      riskLevel: 'Basso',
      frequency: '2-5 trade/giorno',
      tags: ['Intraday', 'No Overnight', 'Breakout', 'M5'],
      tips: [
        'Nessuna posizione overnight: rischio gap eliminato',
        'SL/TP stretti: adatta a spread bassi (broker ECN)',
        'In sessione asiatica darà pochi segnali (range troppo stretto)'
      ]
    },
    {
      name: 'GBPUSD',
      title: 'GBPUSD — Intraday Breakout',
      description: 'Scalping intraday su GBPUSD con M5. Entry su breakout con EMA + RSI confirmation. SL/TP stretti per quick scalps.',
      symbols: ['GBPUSD'],
      timeframe: 'M5',
      polling: '30 sec',
      slRange: '30-200',
      tpRange: '60-400',
      bestSession: 'London (08:00-12:00 UTC)',
      riskLevel: 'Medio',
      frequency: '3-6 trade/giorno',
      tags: ['Scalping', 'Intraday', 'M5', 'Breakout'],
      tips: [
        'GBPUSD è più volatile di EURUSD: SL/TP leggermente più ampi',
        'La sessione London è la migliore (massima liquidità)',
        'Attenzione alle news UK (CPI, BoE decisions)'
      ]
    },
    {
      name: 'GBPJPY',
      title: 'GBPJPY — Trend Scalper',
      description: 'Trend scalping su GBPJPY con M5. Coppia ad alta volatilità: SL/TP più ampi rispetto alle major EUR. Momentum entry con EMA + RSI.',
      symbols: ['GBPJPY'],
      timeframe: 'M5',
      polling: '30-60 sec',
      slRange: '50-400',
      tpRange: '100-800',
      bestSession: 'London + Tokyo overlap (00:00-02:00 UTC) e London (08:00-12:00 UTC)',
      riskLevel: 'Alto',
      frequency: '2-4 trade/giorno',
      tags: ['Volatile', 'Trend', 'Scalping', 'Cross'],
      tips: [
        'GBPJPY ("The Beast") può muoversi 1000+ punti/giorno',
        'Usa lot piccoli: la volatilità è 2-3× quella di EURUSD',
        'Lo spread è più largo: assicurati che TP > 2× spread'
      ]
    },
    {
      name: 'AUDJPY',
      title: 'AUDJPY — Momentum',
      description: 'Momentum entry su AUDJPY con M5. Coppia con volatilità media, adatta a chi cerca un\'alternativa alle major con buon R:R.',
      symbols: ['AUDJPY'],
      timeframe: 'M5',
      polling: '30-60 sec',
      slRange: '30-200',
      tpRange: '60-400',
      bestSession: 'Sydney + Tokyo (00:00-04:00 UTC) e London (08:00-12:00 UTC)',
      riskLevel: 'Medio',
      frequency: '2-4 trade/giorno',
      tags: ['Momentum', 'Cross', 'M5'],
      tips: [
        'AUDJPY reagisce forte ai dati Australiani (employment, RBA)',
        'La sessione asiatica è più attiva rispetto alle EUR pairs',
        'Correlata negativamente con USDJPY in molti periodi'
      ]
    },
    {
      name: 'SCALPER_M1',
      title: 'Scalper M1 — Mean Reversion',
      description: 'Mean-reversion scalper su M1. Buy se prezzo < EMA21 e RSI < 35. Sell se prezzo > EMA21 e RSI > 65. SL/TP stretti per quick scalps. Adatto a mercati in range.',
      symbols: ['EURUSD', 'GBPUSD'],
      timeframe: 'M1',
      polling: '15-30 sec',
      slRange: '50-200',
      tpRange: '100-400',
      bestSession: 'London (08:00-12:00 UTC) — evitare apertura',
      riskLevel: 'Alto',
      frequency: '5-15 trade/giorno',
      tags: ['Scalping', 'Mean Reversion', 'M1', 'High Frequency'],
      tips: [
        'REQUIRE uno spread molto basso (ECN/Raw account, < 0.1 pips)',
        'Non funzionare in trend forte: il prezzo continua a muoversi contro di te',
        'Ideale in range: quando ADX < 20',
        'Attenzione ai costi: con 10+ trade/giorno lo spread incide molto',
        'Polling a 15-30 sec è essenziale per non perdere l\'entry'
      ]
    },
    {
      name: 'BASE_NOHOLD',
      title: 'BASE NoHold — Simple M5',
      description: 'Strategia base su M5 senza overnight hold. Semplice breakout con EMA. Flat prima della chiusura. Utile come fallback o per testare nuovi simboli.',
      symbols: ['EURUSD', 'GBPUSD', 'USDJPY'],
      timeframe: 'M5',
      polling: '30-60 sec',
      slRange: '50-300',
      tpRange: '100-600',
      bestSession: 'London + New York',
      riskLevel: 'Basso',
      frequency: '2-4 trade/giorno',
      tags: ['Simple', 'M5', 'No Overnight', 'Fallback'],
      tips: [
        'La strategia più semplice: buona per iniziare',
        'Nessun overnight risk',
        'Prestazioni moderate: non aspettarti win rate elevati'
      ]
    },
    {
      name: 'SUPER_USDJPY',
      title: 'SUPER USDJPY — Yen Tuned',
      description: 'Variante di SUPER tarata per USDJPY. Stessa logica multi-timeframe con SL/TP range adattati alla volatilità del yen.',
      symbols: ['USDJPY'],
      timeframe: 'M1 + M5 + M15',
      polling: '30-60 sec',
      slRange: '50-300',
      tpRange: '100-600',
      bestSession: 'London + Tokyo + New York',
      riskLevel: 'Medio',
      frequency: '2-4 trade/giorno',
      tags: ['Trend', 'Multi-TF', 'Yen', 'USDJPY'],
      tips: [
        'USDJPY reagisce forte ai yield USA (bond auctions, Fed)',
        'La sessione Tokyo (00:00-04:00 UTC) è attiva per il yen',
        'SL/TP più stretti rispetto a XAUUSD (meno volatile)'
      ]
    },
    {
      name: 'MSFT_PRO',
      title: 'MSFT PRO — Enhanced US Tech',
      description: 'Versione migliorata di MSFT. Aggiunge VWAP filter, RSI più stretto (45-65), skip primi 15 min post-open, EMA gap distance, volume momentum (in aumento), e time exit 45 min. Solo M5+M15.',
      symbols: ['MSFT', 'MSFT.NAS'],
      timeframe: 'M5 + M15',
      polling: '30-60 sec',
      slRange: '150-600 (dinamico ATR)',
      tpRange: '300-1500 (dinamico ATR)',
      bestSession: '09:45-16:00 America/New_York (skip primi 15 min)',
      riskLevel: 'Medio',
      frequency: '1-3 trade/giorno (solo in sessione USA)',
      tags: ['US Stocks', 'VWAP', 'Session Filter', 'Volume Momentum', 'Trend'],
      tips: [
        'Il VWAP filter allinea il trade al flusso istituzionale: buy solo sopra VWAP',
        'I primi 15 min post-open sono rumore: la strategia li salta automaticamente',
        'Volume momentum: richiede volume in aumento, non solo sopra la media',
        'Complementare a MSFT base: MSFT_PRO è più selettiva, meno trade ma qualità superiore'
      ]
    },
    {
      name: 'SESSION_BREAK',
      title: 'Session Break — Range Breakout',
      description: 'Breakout del high/low della sessione precedente. Multi-symbol: forex (ASIA/LONDON/NY in UTC) e stock (giorno precedente). Entry su M5 con volume > 1.5× media. SL al centro del range, TP 1.5× altezza range.',
      symbols: ['XAUUSD', 'EURUSD', 'GBPUSD', 'GBPJPY', 'AUDJPY', 'MSFT', 'NVDA'],
      timeframe: 'M5',
      polling: '30-60 sec',
      slRange: '100-2000 (50% altezza range)',
      tpRange: '200-4000 (1.5× altezza range)',
      bestSession: 'Tutte (dipende dalla sessione precedente)',
      riskLevel: 'Medio',
      frequency: '1-2 trade/giorno (solo se c\'è breakout)',
      tags: ['Breakout', 'Multi-Symbol', 'Session', 'Volume', 'M5'],
      tips: [
        'Funziona meglio quando la sessione precedente ha un range definito (non troppo stretto)',
        'Se il range è < 50 punti (XAUUSD), il breakout è spesso falso: la strategia non darà segnale',
        'Complementare a SUPER: SB tradà i breakout, SUPER tradà il trend in corso',
        'Time exit 2h: se il breakout non decolla, esce da solo'
      ]
    },
    {
      name: 'AUTO',
      title: 'AUTO — Regime Router',
      description: 'Strategia meta che rileva il regime di mercato e delega alla logica ottimale. TREND (ATR% > 60 + EMA dist) → trend following. RANGE (ATR% < 35) → mean reversion VWAP. TRANSITION (35-60) → session breakout. SL/TP e time exit adattivi per regime.',
      symbols: ['XAUUSD', 'EURUSD', 'GBPUSD', 'GBPJPY', 'AUDJPY', 'MSFT', 'NVDA'],
      timeframe: 'M1 + M5 + M15',
      polling: '30-60 sec',
      slRange: '100-2000 (dinamico per regime)',
      tpRange: '200-4000 (dinamico per regime)',
      bestSession: 'Tutte (adattivo)',
      riskLevel: 'Medio',
      frequency: '1-4 trade/giorno (dipende dal regime)',
      tags: ['Meta', 'Regime', 'Adaptive', 'Multi-Symbol', 'Ensemble'],
      tips: [
        'Non è una strategia singola: è un router che attiva la logica giusta per il regime',
        'In TREND usa SL/TP ampi (2×/3× ATR), in RANGE stretti (1.2×/1.8× ATR)',
        'Time exit adattivo: 1h TREND, 30min RANGE, 2h TRANSITION',
        'Ideale come strategia "default" se non vuoi pensare a quale usare'
      ]
    },
    {
      name: 'AUTO_VOTE',
      title: 'AUTO VOTE — Confluence Voting',
      description: '3 strategie votano indipendentemente: TREND (EMA9>EMA21 + HMA slope + trend M15), BREAKOUT (prezzo oltre prev session high/low + volume), MEAN REVERSION (prezzo oltre VWAP 1.5×ATR + RSI estremo). Trade solo se 2+ votano stessa direzione. Alta selettività: meno trade ma con maggiore confidence.',
      symbols: ['XAUUSD', 'EURUSD', 'GBPUSD', 'GBPJPY', 'AUDJPY', 'MSFT', 'NVDA'],
      timeframe: 'M5 + M15',
      polling: '30-60 sec',
      slRange: '150-2000 (2× ATR)',
      tpRange: '300-4000 (3× ATR)',
      bestSession: 'Tutte (confluence)',
      riskLevel: 'Medio',
      frequency: '1-2 trade/giorno (solo con confluence)',
      tags: ['Meta', 'Confluence', 'Voting', 'Multi-Symbol', 'Ensemble'],
      tips: [
        'Più selettiva di AUTO: richiede accordo tra 2+ strategie prima di entrare',
        'I log mostrano quali strategie hanno votato (T↑ T↓ B↑ B↓ M↑ M↓)',
        'SL/TP più ampi (2×/3× ATR) perché la confluence dà più confidence',
        'Time exit 1h: se il trade non decolla in 1h, esce da solo'
      ]
    },
    {
      name: 'AUTO_REVERSAL',
      title: 'AUTO REVERSAL — Contrarian Fade',
      description: 'Sfrutta il disaccordo tra TREND e MEAN REVERSION. Quando il trend è in SELL ma il prezzo è oversold (sotto VWAP - 1.5×ATR, RSI < 35) → reversal BUY (fade il downtrend). Quando il trend è in BUY ma il prezzo è overbought (sopra VWAP + 1.5×ATR, RSI > 65) → reversal SELL. SL stretto 1.5×ATR, TP 2×ATR, time exit 30min.',
      symbols: ['XAUUSD', 'EURUSD', 'GBPUSD', 'GBPJPY', 'AUDJPY', 'MSFT', 'NVDA'],
      timeframe: 'M5 + M15',
      polling: '30-60 sec',
      slRange: '100-1500 (1.5× ATR)',
      tpRange: '200-3000 (2× ATR)',
      bestSession: 'Tutte (contrarian)',
      riskLevel: 'Alto',
      frequency: '1-2 trade/giorno (solo su disaccordo)',
      tags: ['Meta', 'Contrarian', 'Reversal', 'Multi-Symbol', 'Fade'],
      tips: [
        'Entra CONTRO il trend: il trend deve essere attivo ma il prezzo deve essere estremo',
        'Se il trend è forte e non si è esaurito, lo SL stretto (1.5×ATR) limita il danno',
        'Time exit 30min: se la reversal non parte subito, il trade fallisce',
        'Complementare a AUTO_VOTE: AV cerca consenso, AR cerca disaccordo'
      ]
    },
    {
      name: 'MULTI_AI',
      title: 'MULTI AI — Basket multi-simbolo con LLM',
      description: 'Strategia multi-simbolo: per ogni simbolo del basket chiede a un LLM (OpenRouter/DashScope) oppure al fallback deterministico (score SUPER_DM) action BUY/SELL/HOLD, confidenza e SL/TP. Gestisce fino a max_positions posizioni in parallelo. Uscita solo su flip (segnale opposto con confidenza sufficiente) o SL/TP broker — non su HOLD. Parametri JSON per-trader.',
      symbols: ['XAUUSD', 'EURUSD', 'GBPUSD'],
      timeframe: 'M1 + M5 + M15',
      polling: '60 sec (Intervallo del trader)',
      slRange: 'Dalla decisione LLM o 500/600 (fallback)',
      tpRange: 'Dalla decisione LLM o 600 (fallback)',
      bestSession: 'Dipende dal basket (filtro sessioni del trader)',
      riskLevel: 'Medio',
      frequency: 'Dipende da llm_interval e dall’esito della decisione',
      tags: ['LLM', 'Multi-Symbol', 'Portfolio', 'JSON Params', 'OpenRouter', 'DashScope'],
      tips: [
        'Parametri JSON: symbols, max_positions, min_confidence, llm_interval, model, base_url',
        'Senza API key usa lo score deterministico SUPER_DM (soglia 0.65)',
        'Uscita solo su flip: BUY si chiude solo se arriva SELL con conf ≥ soglia (o viceversa). HOLD non chiude.',
        'SL/TP sono gestiti dal broker: la posizione ha spazio per respirare senza essere chiusa dal churn',
        'Ogni trader ha la propria cache decisioni: puoi avere più MULTI_AI con basket diversi',
        'Per usare Qwen (DashScope): base_url=https://dashscope.aliyuncs.com/compatible-mode/v1, model=qwen-plus',
        'Attenzione: i punti SL/TP vengono convertiti con il point del simbolo — per FX e JPY vanno adattati',
        'Il blocco notte 00-05 e il calendario weekend sono pensati per XAUUSD: verifica sugli altri strumenti'
      ]
    },
    {
      name: 'SMC_OB',
      title: 'SMC OB — Order Block + Liquidity Sweep',
      description: 'Strategia Smart Money Concepts su M15. Rileva un liquidity sweep (il prezzo buca un swing low/high con la wick ma chiude oltre lo swing = rejection), identifica l\'Order Block (ultima candela contraria prima dell\'impulso post-sweep) e entra quando il prezzo torna nella zona OB. SL oltre l\'estremo dello sweep, TP a 2R. Filtro ADX > 20 per richiedere direzione.',
      symbols: ['XAUUSD', 'EURUSD', 'GBPUSD', 'USDJPY', 'GBPJPY', 'AUDJPY'],
      timeframe: 'M15',
      polling: '60 sec',
      slRange: '200-2000 (distanza sweep extreme)',
      tpRange: '400-4000 (2R dal SL)',
      bestSession: 'London + New York (08:00-16:00 UTC)',
      riskLevel: 'Medio',
      frequency: '2-5 trade/giorno',
      tags: ['SMC', 'Order Block', 'Liquidity Sweep', 'Price Action', 'M15'],
      tips: [
        'Non è una strategia indicator-based: si basa su price action istituzionale (dove gli istituzionali piazzano ordini)',
        'Lo sweep è il timing (stop hunt), l\'OB è il prezzo di entry: entri DOVE gli istituzionali hanno ordinato',
        'ADX > 20 è obbligatorio: in range puro gli OB non funzionano (il prezzo li attraversa senza reagire)',
        'L\'OB è valido per max 20 candele dopo lo sweep: se il prezzo non torna, il setup scade',
        'Funziona su forex + gold: NON usarla su azioni (i gap overnight rompono la continuità)',
        'Complementare a SUPER: SUPER tradà il trend in corso, SMC_OB tradà il ritorno a zone istituzionali dopo uno sweep',
        'SL è oltre l\'estremo dello sweep (la wick che ha bucato lo swing): se il prezzo torna lì, lo sweep era reale e il setup è invalido'
      ]
    }
  ];

  get riskColors(): { [key: string]: string } {
    return { 'Basso': 'risk-low', 'Medio': 'risk-medium', 'Alto': 'risk-high' };
  }
}
