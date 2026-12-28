"""Provenance of the news used, and which assets may be traded at all."""
from dataclasses import replace
import json
from unittest.mock import Mock
import pandas as pd
from app.evidence import provenance
from app.research import Research
from test_system import TempCase


class EvidenceTests(TempCase):
    def test_provenance_is_reproducible_and_contains_no_credentials(self):
        news=[{'id':1,'title':'Evidence','url':'https://example.org','published_at':'2026-10-22T10:00:00Z'}]
        at=pd.Timestamp('2026-10-22T11:00:00Z')
        record=provenance('SPY',news,at,'llama','routed',{'bar_at':'bar','horizon':'next session'})
        again=provenance('SPY',news,at,'llama','routed')
        self.assertEqual(record['news_sha256'],again['news_sha256'])
        self.assertEqual(record['input_bar'],'bar')
        self.assertEqual(len(record['news_sha256']),64)
        self.assertNotIn(self.cfg.api_key,json.dumps(record))

    def test_news_window_excludes_future_stale_undated_and_duplicate_articles(self):
        r=Research(self.cfg,self.store)
        r.as_of=pd.Timestamp('2026-10-22T11:00:00Z').to_pydatetime()
        item=lambda stamp,url='https://example.org': {'headline':'news','url':url,'created_at':stamp,'summary':'s'}
        items=[item('2026-10-22T10:00:00Z'),item('2026-10-22T10:00:00Z'),
               item('2026-10-22T11:01:00Z','https://future.org'),item(None),
               item('2026-10-18T10:00:00Z','https://old.org')]
        sources,warnings=r.news('SPY',{'SPY':items})
        self.assertEqual(len(sources),1)
        self.assertEqual(sources[0]['id'],1)
        self.assertEqual(warnings,[])

    def test_legacy_auto_setting_discovers_llama_once_per_run(self):
        r=Research(replace(self.cfg,llm_models=('auto',)),self.store)
        response=Mock()
        response.json.return_value={'data':[{'id':'other-model'},{'id':'llama-installed'}]}
        r.http.get=Mock(return_value=response)
        self.assertEqual(r.models(),['llama-installed'])
        self.assertEqual(r.models(),['llama-installed'])
        r.http.get.assert_called_once()


class StockOnlyBoundaryTests(TempCase):
    def test_non_equity_asset_cannot_enter_through_generic_executor(self):
        from app.execution import Executor
        broker=Mock(base='paper')
        broker.asset.return_value={'tradable':True,'status':'active','class':'crypto'}
        self.store.set('entries_enabled',True)
        result=Executor(self.cfg,self.store,broker).execute('OTHER','BUY','2026-10-22',
            {'status':'ACTIVE','equity':'10000','cash':'10000','buying_power':'10000'},[],[],stop_fraction=.15)
        self.assertIn('nicht handelbar', result)
        broker.submit.assert_not_called()
