"""Dev tool: compares Dukascopy gold H1 bars (built from github.com/Touhid-HZ/xauusd-tick-data-2026) with OANDA gold (v4 data)
over Jul 6 to Nov 12, 2026, and runs v2 on both. Paths point at the build machine; output is in replay-check/."""
import sys; sys.path.insert(0,'/mnt/project-files/xauusd-strategy/forward-test')
import numpy as np, pandas as pd, tomllib
from fwd import strategy as S
AGG={'open':'first','high':'max','low':'min','close':'last','volume':'sum'}
oa=pd.read_pickle('data/XAUUSD_oanda_h1.pkl')[['open','high','low','close','volume']]
du=pd.read_pickle('data/XAUUSD_duka_h1.pkl')
cut=pd.Timestamp('2026-07-06'); end=pd.Timestamp('2026-11-12')
sp=pd.concat([oa[oa.index<cut],du[(du.index>=cut)&(du.index<end)]])
oa2=oa[oa.index<end]
def bars(h): return h.resample('4h').agg(AGG).dropna(), h.resample('1D').agg(AGG).dropna()
a4,a1=bars(oa2); b4,b1=bars(sp)
ix=a4.index.intersection(b4.index); ix=ix[ix>=cut]
d=(a4.loc[ix,'close']-b4.loc[ix,'close']).abs()
print('H4 bars compared',len(ix),'only in OANDA',len(a4.index[a4.index>=cut].difference(b4.index)),'only in Duka',len(b4.index[b4.index>=cut].difference(a4.index)))
print('close diff median $%.2f, 95th pct $%.2f, max $%.2f; high diff median $%.2f'%(d.median(),d.quantile(.95),d.max(),(a4.loc[ix,'high']-b4.loc[ix,'high']).abs().median()))
mkt=tomllib.load(open('/mnt/project-files/xauusd-strategy/forward-test/config.toml','rb'))['markets']['XAUUSD']
ra,ea=S.run_market(a4,a1,mkt,cut); rb,eb=S.run_market(b4,b1,mkt,cut)
same=0; tot=0
for nm in ra:
    sa=pd.Series(ra[nm]['sig'],index=a4.index[a4.index>=cut]).reindex(ix); sb=pd.Series(rb[nm]['sig'],index=b4.index[b4.index>=cut]).reindex(ix)
    same+=(sa==sb).sum(); tot+=len(ix)
    ta=[(t['entry_time'],round(t['pnl'],1)) for t in ra[nm]['trades']]; tb=[(t['entry_time'],round(t['pnl'],1)) for t in rb[nm]['trades']]
    print(nm,'trades OANDA',len(ta),'Duka',len(tb),'same entry bar',len(set(x[0] for x in ta)&set(x[0] for x in tb)),
          'P&L OANDA %.0f Duka %.0f'%(sum(x[1] for x in ta),sum(x[1] for x in tb)))
print('signal agreement %.2f%%'%(100*same/tot), 'total P&L OANDA %.0f Duka %.0f'%(ea.iloc[-1],eb.iloc[-1]))
