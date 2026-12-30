import requests
from requests.exceptions import ConnectionError as _ReqConnError, Timeout as _ReqTimeout
import urllib3
# companiesmarketcap.com uses a certificate chain that Python cannot verify on
# Windows even with certifi (intermediate CA cross-signing issue).  verify=False
# is intentional and scoped to this read-only public data scraper.
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
from bs4 import BeautifulSoup
import pandas as pd
from datetime import datetime, timedelta
import time
import os
import random

import yfinance as yf
import json
import argparse
import sys
import os

# Add parent directory to path to import config
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config

# Global Constants
DATA_DIR = config.DATA_DIR

# OHLCV field names — used to distinguish price fields from ticker symbols in MultiIndex columns
_OHLCV_FIELDS = frozenset({'Open', 'High', 'Low', 'Close', 'Volume', 'Adj Close', 'Dividends', 'Stock Splits'})


def _extract_ticker_df(data: pd.DataFrame, sym: str):
    """Extract a single ticker's DataFrame from a yf.download multi-ticker result.

    yfinance 1.x returns (Field, Ticker) MultiIndex; older versions returned (Ticker, Field).
    Handles both layouts plus single-ticker (flat columns) downloads.
    """
    if data is None or data.empty:
        return None
    try:
        if not isinstance(data.columns, pd.MultiIndex):
            df = data.dropna(how='all')
            return df if not df.empty else None
        lvl0 = data.columns.get_level_values(0).unique()
        lvl1 = data.columns.get_level_values(1).unique()
        if sym in lvl0:
            # Old format: (Ticker, Field)
            df = data[sym].dropna(how='all')
        elif sym in lvl1:
            # New format: (Field, Ticker)
            df = data.xs(sym, axis=1, level=1).dropna(how='all')
        else:
            return None
        return df if not df.empty else None
    except Exception:
        return None


def _available_tickers(data: pd.DataFrame):
    """Return ticker symbols present in a yf.download multi-ticker result."""
    if data is None or data.empty:
        return []
    try:
        if not isinstance(data.columns, pd.MultiIndex):
            return []
        for i in range(data.columns.nlevels):
            lvl = data.columns.get_level_values(i).unique().tolist()
            if not all(v in _OHLCV_FIELDS for v in lvl):
                return lvl
    except Exception:
        pass
    return []

def get_companies_from_page(page_num):
    """
    Scrapes a single page of companiesmarketcap.com.
    Returns a list of dicts: {'rank': int, 'name': str, 'symbol': str, 'market_cap': str}
    """
    url = f"https://companiesmarketcap.com/page/{page_num}/"
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
    }
    
    print(f"Scraping page {page_num}...")
    try:
        # Retry transient network failures (e.g. WinError 10054 connection reset)
        response = None
        for attempt in range(4):
            try:
                response = requests.get(url, headers=headers, verify=False, timeout=30)
                response.raise_for_status()
                break
            except (_ReqConnError, _ReqTimeout) as net_err:
                if attempt == 3:
                    raise
                wait = 3 * (attempt + 1)
                print(f"  Page {page_num}: {type(net_err).__name__}, retrying in {wait}s...", flush=True)
                time.sleep(wait)

        soup = BeautifulSoup(response.text, 'html.parser')
        companies = []
        
        rows = soup.find_all('tr')
        
        for row in rows:
            if not row.find('td', class_='name-td'):
                continue
                
            try:
                code_div = row.find('div', class_='company-code')
                if not code_div:
                    continue
                # The site nests the rank in a <span class="rank"> inside company-code;
                # drop it so "1" + "AAPL" doesn't become the bogus ticker "1AAPL".
                for rank_el in code_div.find_all('span', class_='rank'):
                    rank_el.decompose()
                symbol = code_div.text.strip()
                
                name_div = row.find('div', class_='company-name')
                name = name_div.text.strip() if name_div else "Unknown"

                cols = row.find_all('td')
                mcap = "N/A"
                for col in cols:
                    if '$' in col.text:
                        mcap = col.text.strip()
                        break
                
                companies.append({
                    'symbol': symbol,
                    'name': name,
                    'market_cap': mcap
                })
            except Exception as e:
                continue
                
        return companies
        
    except Exception as e:
        print(f"Error scraping page {page_num}: {e}")
        return []

def is_likely_us_stock(symbol):
    """
    Heuristic: US stocks usually don't have a dot, or have .A/.B
    """
    if '.' in symbol:
        parts = symbol.split('.')
        suffix = parts[-1]
        if suffix in ['A', 'B']:
            return True
        return False
    return True

# NYSE/NASDAQ exchange identifiers from Yahoo Finance
NYSE_NASDAQ_EXCHANGES = frozenset({
    'NYQ', 'NMS', 'NASDAQ', 'NasdaqGS', 'NCM', 'NGM', 'New York Stock Exchange',
    'NASDAQ Global Select', 'NASDAQ Capital Market', 'NASDAQ Global Market'
})

def _normalize_sector_for_match(sector_str):
    """Normalize sector for matching: strip ' sector' suffix, lowercase. yfinance may return 'Energy Sector' or 'Energy'."""
    if not sector_str:
        return ''
    s = str(sector_str).strip().lower().replace(' sector', '').strip()
    return s

def is_nyse_or_nasdaq(exchange):
    """Return True if exchange is NYSE or NASDAQ."""
    if not exchange:
        return False
    ex = str(exchange).strip().upper()
    return ex in {e.upper() for e in NYSE_NASDAQ_EXCHANGES}

def get_current_price(symbol):
    """Fetches current price for a symbol. Returns float or None."""
    try:
        ticker = yf.Ticker(symbol)
        info = ticker.info
        price = info.get('regularMarketPrice') or info.get('currentPrice') or info.get('previousClose')
        return float(price) if price is not None else None
    except Exception:
        return None

def get_exchange_cached(symbol, db):
    """
    Get exchange for a symbol. Checks DB first; if missing, fetches from yfinance and saves to DB.
    Returns exchange string (e.g. 'NMS', 'NYQ') or None.
    """
    ex = db.get_exchange(symbol)
    if ex is not None:
        return ex
    ex, _ = get_metadata_cached(symbol, db)
    return ex

def get_metadata_cached(symbol, db):
    """
    Get (exchange, sector) for a symbol. Checks DB first; if either missing, fetches from yfinance
    and saves both. Returns (exchange, sector) - either may be None.
    """
    ex = db.get_exchange(symbol)
    sec = db.get_sector(symbol)
    if ex is not None and sec is not None:
        return (ex, sec)
    try:
        ticker = yf.Ticker(symbol)
        info = ticker.info
        ex_new = ex or (info.get('exchange') or info.get('exchangeName'))
        sec_new = sec or info.get('sector')
        if ex_new:
            db.save_exchange(symbol, ex_new)
        if sec_new:
            db.save_sector(symbol, sec_new)
        return (ex_new, sec_new)
    except Exception:
        return (ex, sec)

def get_pe_ratio(symbol):
    """
    Fetches P/E ratio for a single symbol.
    Returns float or None.
    """
    try:
        ticker = yf.Ticker(symbol)
        # Try fast_info first (sometimes works for basic stats?) - No, usually .info
        # .info is expensive but necessary for P/E
        info = ticker.info
        pe = info.get('trailingPE')
        if pe is None:
            pe = info.get('forwardPE') # Fallback? Maybe strict on trailing.
        return pe
    except Exception:
        return None

def parse_market_cap(mcap_str):
    """
    Parses market cap string like '$1.5 B', '$500 M' to Billions (float).
    Returns None if parsing fails.
    """
    if not mcap_str or mcap_str == 'N/A':
        return None
        
    try:
        # Remove '$' and spacing
        clean_str = mcap_str.replace('$', '').strip()
        
        if clean_str.endswith('B'):
            return float(clean_str[:-1].strip())
        elif clean_str.endswith('T'):
            return float(clean_str[:-1].strip()) * 1000
        elif clean_str.endswith('M'):
            return float(clean_str[:-1].strip()) / 1000
        else:
            return 0.0 # Unknown or small
    except:
        return None

def process_batch(companies, min_history, min_ipo_age, max_ipo_age, max_pe_by_sector=None, min_market_cap=None,
                  min_price=None, nyse_nasdaq_only=True, industries=None):
    """
    Takes a list of company dicts.
    Filters by Market Cap (Pre-fetch), Date and P/E (Post-fetch).
    max_pe_by_sector: dict mapping sector name -> max P/E (e.g. {"Technology": 30, "Healthcare": 25})
    Uses SQLite DB to store/retrieve historical data, speeding up subsequent runs.
    """
    try:
        from db_manager import DBManager
    except ImportError:
        # Fallback if running as script from a different dir
        sys.path.append(os.path.dirname(os.path.abspath(__file__)))
        from db_manager import DBManager

    db = DBManager()
    
    today = datetime.now()
    max_start_date_history = today - timedelta(days=int(min_history*365))
    
    max_start_date_ipo = today - timedelta(days=int(min_ipo_age*365))
    # When min_ipo == max_ipo, treat as "at least min_ipo years" (no upper bound) to avoid impossible 1-day window
    min_start_date_ipo = today - timedelta(days=int(max_ipo_age*365)) if max_ipo_age != min_ipo_age else None
    
    # 1. pre-filter symbols (US Only AND Market Cap)
    candidates = []
    skipped_non_us = 0
    skipped_mcap = 0
    
    stop_scan = False
    for c in companies:
        if min_market_cap is not None:
            mcap_val = parse_market_cap(c.get('market_cap'))
            if mcap_val is not None and mcap_val < min_market_cap:
                skipped_mcap += 1
                stop_scan = True
                print(f"DEBUG: Scraper Stop Condition Met: {c['symbol']} Market Cap {mcap_val} < {min_market_cap}")
                break 
                
            if mcap_val is None:
                continue

        if is_likely_us_stock(c['symbol']):
            candidates.append(c)
        else:
            skipped_non_us += 1
            
    if not candidates:
        return [], {"Non_US": skipped_non_us}, stop_scan
        
    # 2. Batch Download Strategy
    # Separation into: 
    # A) Fresh Download (Not in DB)
    # B) Incremental Update (In DB, needs latest data)
    
    symbols_fresh = []
    symbols_update = {} # date_str -> list of symbols
    
    # We will load data into this map to process filters later
    # Format: {symbol: dataframe}
    data_map = {} 
    
    print(f"Checking local database for {len(candidates)} candidates...", flush=True)
    
    for c in candidates:
        sym = c['symbol']
        last_date = db.get_latest_date(sym)
        
        if last_date:
            # Check if we need to update
            # If last_date is yesterday or today, we are good.
            # If last_date < today - 1 day, we download.
            # Actually, just download from last_date + 1 day
            
            # Load what we have
            df_existing = db.load_history(sym)
            data_map[sym] = df_existing
            
            next_day = last_date + timedelta(days=1)
            if next_day.date() <= today.date():
                date_str = next_day.strftime('%Y-%m-%d')
                if date_str not in symbols_update:
                    symbols_update[date_str] = []
                symbols_update[date_str].append(sym)
        else:
            symbols_fresh.append(sym)
            
    # Execute Fresh Downloads
    if symbols_fresh:
        print(f"Downloading full history for {len(symbols_fresh)} new stocks...", flush=True)
        try:
            # Use 'max' for fresh
            data = yf.download(symbols_fresh, period="max", group_by='ticker', auto_adjust=True, progress=False, threads=True)
            
            # Save to DB and Update data_map
            if len(symbols_fresh) == 1:
                sym = symbols_fresh[0]
                df = _extract_ticker_df(data, sym) if isinstance(data.columns, pd.MultiIndex) else (data.dropna(how='all') if not data.empty else None)
                if df is not None:
                    db.save_history(sym, df)
                    data_map[sym] = df
            else:
                for sym in symbols_fresh:
                    df = _extract_ticker_df(data, sym)
                    if df is not None:
                        db.save_history(sym, df)
                        data_map[sym] = df
        except Exception as e:
            print(f"Fresh batch download failed: {e}")

    # Execute Updates
    if symbols_update:
        print(f"Updating {sum(len(v) for v in symbols_update.values())} stocks with new data...", flush=True)
        for start_date, syms in symbols_update.items():
            try:
                # If start date is in future (e.g. today is Sat, last data Fri), yf might return empty.
                data = yf.download(syms, start=start_date, group_by='ticker', auto_adjust=True, progress=False, threads=True)
                
                # Save to DB and Update data_map
                if len(syms) == 1:
                    sym = syms[0]
                    df = _extract_ticker_df(data, sym) if isinstance(data.columns, pd.MultiIndex) else (data.dropna(how='all') if not data.empty else None)
                    if df is not None:
                        db.save_history(sym, df)
                        if sym in data_map:
                            data_map[sym] = pd.concat([data_map[sym], df])
                            data_map[sym] = data_map[sym][~data_map[sym].index.duplicated(keep='last')]
                else:
                    for sym in syms:
                        df = _extract_ticker_df(data, sym)
                        if df is not None:
                            db.save_history(sym, df)
                            if sym in data_map:
                                data_map[sym] = pd.concat([data_map[sym], df])
                                data_map[sym] = data_map[sym][~data_map[sym].index.duplicated(keep='last')]
            except Exception as e:
                print(f"Update batch ({start_date}) failed: {e}")

    # 3. Process Logic
    accepted = []
    stats = {
        "Scanned": len(companies),
        "Non_US": skipped_non_us,
        "Too_Old": 0, 
        "Too_New": 0, 
        "Skipped_PE": 0,
        "Skipped_Market_Cap": skipped_mcap,
        "Skipped_Exchange": 0,
        "Skipped_Price": 0,
        "Skipped_Industry": 0,
        "Errors": 0,
        "Selected": 0
    }
    
    for c in candidates:
        sym = c['symbol']
        
        # Get dataframe from map
        df = data_map.get(sym)
        
        if df is None or df.empty:
            stats["Errors"] += 1
            continue
            
        try:
            # Cache exchange and sector in DB for future lookups (avoids API calls on next run)
            c['exchange'], c['sector'] = get_metadata_cached(sym, db)
            # Exchange filter: NYSE/NASDAQ only
            if nyse_nasdaq_only and not is_nyse_or_nasdaq(c['exchange']):
                stats["Skipped_Exchange"] += 1
                continue
            # Industry filter: only include selected sectors (case-insensitive)
            # Normalize sector: yfinance may return "Energy Sector" or "Energy" - strip " sector" suffix
            if industries and len(industries) > 0:
                sector_raw = (c.get('sector') or '').strip().lower()
                sector = sector_raw.replace(' sector', '').strip() if sector_raw else ''
                inds_lower = [str(s).strip().lower().replace(' sector', '').strip() for s in industries]
                if sector not in inds_lower:
                    stats["Skipped_Industry"] += 1
                    continue
            start_date = df.index[0]
            if start_date.tzinfo:
                start_date = start_date.tz_localize(None)
                
            # Date Checks
            if start_date > max_start_date_ipo: 
                stats["Too_New"] += 1 
                continue

            if min_start_date_ipo is not None and start_date < min_start_date_ipo:
                stats["Too_Old"] += 1
                continue
                
            if start_date > max_start_date_history:
                 stats["Too_New"] += 1
                 continue
            
            # P/E Check (Fetch always for downstream, filter if requested for this sector)
            pe = get_pe_ratio(sym)
            sector = c.get('sector')
            max_pe = max_pe_by_sector.get(sector) if (max_pe_by_sector and sector) else None
            if max_pe is not None:
                if pe is not None and pe > 0 and pe > max_pe:
                    stats["Skipped_PE"] += 1
                    continue
            # Current price filter (min only)
            if min_price is not None:
                price = get_current_price(sym)
                if price is not None and price < min_price:
                    stats["Skipped_Price"] += 1
                    continue
            
            # Accepted
            c['start_date'] = str(start_date.date())
            c['pe_ratio'] = pe 
                
            accepted.append(c)
            stats["Selected"] += 1
            
            # Save CSV for downstream modules (Backwards Compatibility)
            if not os.path.exists(DATA_DIR):
                os.makedirs(DATA_DIR)
            df.to_csv(f"{DATA_DIR}/{sym}.csv")
            
            pe_str = f" P/E: {pe:.2f}" if (max_pe is not None and pe is not None) else ""
            ex_str = f" [{c.get('exchange', '')}]" if c.get('exchange') else ""
            print(f"[MATCH] {sym}: Started {start_date.date()} (Cap: {c['market_cap']}){pe_str}{ex_str}", flush=True)

        except Exception as e:
            print(f"Error processing {sym}: {e}")
            stats["Errors"] += 1
            
    return accepted, stats, stop_scan

def main():
    parser = argparse.ArgumentParser(description="Scrape US Stocks with Filters")
    parser.add_argument("--min-history", type=float, default=5, help="Minimum years of history")
    parser.add_argument("--min-ipo", type=float, default=5, help="Minimum years since IPO")
    parser.add_argument("--max-ipo", type=float, default=10, help="Maximum years since IPO")
    parser.add_argument("--max-pe-by-sector", type=str, default=None,
                        help="JSON dict sector->max P/E (e.g. {\"Technology\":30,\"Healthcare\":25})")
    parser.add_argument("--min-market-cap", type=float, default=None, help="Minimum Market Cap in Billions")
    parser.add_argument("--min-price", type=float, default=None, help="Minimum current stock price ($)")
    parser.add_argument("--max-price", type=float, default=None, help="Maximum current stock price ($)")
    parser.add_argument("--no-exchange-filter", action="store_true", help="Disable NYSE/NASDAQ-only filter")
    parser.add_argument("--industries", type=str, default=None,
                        help="Comma-separated sectors to include (e.g. Technology,Healthcare). Empty=all.")
    parser.add_argument("--max-pages", type=int, default=200, help="Max pages to scan")
    
    args = parser.parse_args()
    nyse_nasdaq_only = not args.no_exchange_filter
    industries = [s.strip() for s in (args.industries or "").split(",") if s.strip()] or None

    max_pe_by_sector = None
    if args.max_pe_by_sector:
        try:
            max_pe_by_sector = json.loads(args.max_pe_by_sector)
            if not isinstance(max_pe_by_sector, dict):
                max_pe_by_sector = None
        except (json.JSONDecodeError, TypeError):
            max_pe_by_sector = None

    price_range = f"> ${args.min_price}" if args.min_price else "Any"
    pe_info = f"P/E by sector: {max_pe_by_sector}" if max_pe_by_sector else "P/E: None"
    print(f"=== Stock Data Agent: Scan (IPO {args.min_ipo}-{args.max_ipo}y, Hist {args.min_history}y, {pe_info}, Cap > {args.min_market_cap}B, Price {price_range}, NYSE/NASDAQ: {nyse_nasdaq_only}) ===")
    
    collected_stocks = []
    
    total_stats = {
        "Scanned": 0,
        "Non_US": 0,
        "Too_Old": 0,
        "Too_New": 0,
        "Skipped_PE": 0,
        "Skipped_Market_Cap": 0,
        "Skipped_Exchange": 0,
        "Skipped_Price": 0,
        "Skipped_Industry": 0,
        "Errors": 0,
        "Selected": 0
    }
    
    page = 1
    MAX_PAGES = args.max_pages
    
    while page <= MAX_PAGES:
        print(f"\n--- Processing Page {page}/{MAX_PAGES} ---", flush=True)
        companies = get_companies_from_page(page)
        
        if not companies:
            print("No companies found or end of list.")
            break
            
        print(f"Found {len(companies)} companies. Checking filters...", flush=True)
        
        accepted_batch, batch_stats, stop_scan = process_batch(
            companies, args.min_history, args.min_ipo, args.max_ipo, max_pe_by_sector,
            min_market_cap=args.min_market_cap, min_price=args.min_price,
            nyse_nasdaq_only=nyse_nasdaq_only, industries=industries
        )
        
        for k, v in batch_stats.items():
            if k in total_stats:
                total_stats[k] += v
            else:
                total_stats[k] = v
                
        collected_stocks.extend(accepted_batch)
        
        print(f"Batch Result: {len(accepted_batch)} matches. Total Collected: {len(collected_stocks)}", flush=True)
        
        if stop_scan:
            print(f"Min Market Cap {args.min_market_cap}B reached. Stopping scan.")
            break
            
        page += 1
        time.sleep(1) 
        
    print(f"\nCollection Complete! Found {len(collected_stocks)} stocks out of {total_stats['Scanned']} scanned.")
    print("Final Stats:", json.dumps(total_stats, indent=2))
    
    # Ensure valid CSV with headers even when 0 stocks (avoids EmptyDataError downstream)
    EXPECTED_COLUMNS = ['symbol', 'name', 'market_cap', 'sector', 'exchange', 'start_date', 'pe_ratio']
    df_meta = pd.DataFrame(collected_stocks, columns=EXPECTED_COLUMNS if not collected_stocks else None)
    df_meta.to_csv(os.path.join(DATA_DIR, "top_100_new_stocks.csv"), index=False)
    
    # Save Stats for Waterfall
    total_stats["Parameters"] = {
        "Min_History": args.min_history,
        "Min_IPO": args.min_ipo,
        "Max_IPO": args.max_ipo,
        "Max_PE_By_Sector": max_pe_by_sector,
        "Min_Market_Cap": args.min_market_cap,
        "Min_Price": args.min_price,
        "NYSE_NASDAQ_Only": nyse_nasdaq_only,
        "Industries": industries
    }
    
    print(f"DEBUG: Saving stats with parameters: {total_stats['Parameters']}")
    with open(os.path.join(DATA_DIR, "scraping_stats.json"), "w") as f:
        json.dump(total_stats, f, indent=2)
        
    print("Metadata saved to 'top_100_new_stocks.csv'. Stats to 'scraping_stats.json'.")

if __name__ == "__main__":
    main()
