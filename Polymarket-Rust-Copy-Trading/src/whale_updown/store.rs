use anyhow::Result;
use std::collections::{BTreeMap, HashMap};
use std::path::{Path, PathBuf};
use std::sync::Mutex;

use crate::whale_updown::snapshot::{MultiMarketWhaleFile, Rolling};

pub struct WhaleFileStore {
    pub output_dir: PathBuf,
    /// Whale address → rolling state keyed by canonical asset (`BTC`, `SOL`, …), one slug per asset.
    inner: Mutex<HashMap<String, HashMap<String, Rolling>>>,
}

impl WhaleFileStore {
    pub fn new(output_dir: PathBuf, whales: &[String]) -> Self {
        let mut m = HashMap::new();
        for w in whales {
            m.insert(w.clone(), HashMap::new());
        }
        Self {
            output_dir,
            inner: Mutex::new(m),
        }
    }

    fn market_key(slug: &str, event_slug: &str) -> String {
        if !event_slug.is_empty() {
            event_slug.to_string()
        } else {
            slug.to_string()
        }
    }

    /// Map `btc-updown-5m-…` → `BTC` so each asset keeps only the **latest** slug window.
    fn canonical_asset_bucket(market_id: &str) -> String {
        let lower = market_id.to_lowercase();
        let prefix = lower.split("-updown-").next().unwrap_or("").trim();
        match prefix {
            "btc" | "bitcoin" => "BTC".to_string(),
            "eth" | "ethereum" => "ETH".to_string(),
            "sol" | "solana" => "SOL".to_string(),
            "xrp" | "ripple" => "XRP".to_string(),
            _ => market_id.to_string(),
        }
    }

    /// JSON (**all** monitored markets for that whale), same indentation style as typical `*.json`
    /// tooling (2-space pretty print).
    pub fn ingest_buy(
        &self,
        whale: &str,
        slug: &str,
        event_slug: &str,
        title: &str,
        price: f64,
        up: bool,
    ) -> Result<()> {
        let w = whale.trim().to_lowercase();
        let mk = Self::market_key(slug, event_slug);
        let bucket = Self::canonical_asset_bucket(&mk);

        let mut g = self
            .inner
            .lock()
            .map_err(|_| anyhow::anyhow!("whale store lock poisoned"))?;
        let by_market = g
            .get_mut(&w)
            .ok_or_else(|| anyhow::anyhow!("unknown whale {}", w))?;

        by_market.retain(|_, r| {
            Self::canonical_asset_bucket(&r.slug) != bucket || r.slug.as_str() == slug
        });

        if let Some(lk) = by_market
            .iter()
            .find(|(k, r)| *k != &bucket && r.slug.as_str() == slug)
            .map(|(k, _)| k.clone())
        {
            if let Some(v) = by_market.remove(&lk) {
                by_market.insert(bucket.clone(), v);
            }
        }

        let rolling = by_market.entry(bucket.clone()).or_insert_with(|| {
            Rolling::new(slug.to_string(), event_slug.to_string(), title.to_string())
        });

        if rolling.slug.as_str() != slug || rolling.event_slug.as_str() != event_slug {
            rolling.reset_for_market(slug.to_string(), event_slug.to_string(), title.to_string());
        } else {
            rolling.title = title.to_string();
        }

        if up {
            rolling.on_buy_up(price);
        } else {
            rolling.on_buy_down(price);
        }

        let mut markets = BTreeMap::new();
        for (key, roll) in by_market.iter() {
            markets.insert(key.clone(), roll.to_snapshot());
        }
        let file = MultiMarketWhaleFile { markets };
        drop(g);
        Self::write_file(&self.output_dir, &w, &file)
    }

    fn write_file(dir: &Path, whale: &str, file: &MultiMarketWhaleFile) -> Result<()> {
        std::fs::create_dir_all(dir)?;
        let path = dir.join(format!("{}.jsonl", whale));
        let body = serde_json::to_string_pretty(file)?;
        std::fs::write(&path, format!("{}\n", body))?;
        Ok(())
    }
}
