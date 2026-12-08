//! Rolling buy averages and JSONL snapshot record.

use chrono::Utc;
use serde::Serialize;
use std::collections::{BTreeMap, VecDeque};

const WINDOW: usize = 3;

/// One whale file (`<addr>.jsonl`) aggregates monitored Up/Down markets for that trader.
#[derive(Debug, Serialize)]
pub struct MultiMarketWhaleFile {
    /// Keys are canonical asset tickers (`BTC`, `ETH`, …) when recognized; one entry per asset (latest 5m/15m slug only).
    pub markets: BTreeMap<String, WhaleSnapshot>,
}

#[derive(Debug, Clone, Serialize)]
pub struct WhaleSnapshot {
    pub slug: String,
    #[serde(skip_serializing_if = "String::is_empty")]
    pub event_slug: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub title: Option<String>,
    #[serde(rename = "UpBought")]
    pub up_bought: Option<f64>,
    #[serde(rename = "DownBought")]
    pub down_bought: Option<f64>,
    pub up_buy_count: u32,
    pub down_buy_count: u32,
    pub updated_at_ms: i64,
}

pub struct Rolling {
    pub slug: String,
    pub event_slug: String,
    pub title: String,
    up: VecDeque<f64>,
    down: VecDeque<f64>,
    up_count: u32,
    down_count: u32,
}

impl Rolling {
    pub fn new(slug: String, event_slug: String, title: String) -> Self {
        Self {
            slug,
            event_slug,
            title,
            up: VecDeque::new(),
            down: VecDeque::new(),
            up_count: 0,
            down_count: 0,
        }
    }

    /// New Polymarket window (e.g. next 5m slug) for the same asset — drop rolling buy history.
    pub fn reset_for_market(&mut self, slug: String, event_slug: String, title: String) {
        self.slug = slug;
        self.event_slug = event_slug;
        self.title = title;
        self.up.clear();
        self.down.clear();
        self.up_count = 0;
        self.down_count = 0;
    }

    fn push_window(q: &mut VecDeque<f64>, price: f64) {
        q.push_back(price);
        while q.len() > WINDOW {
            q.pop_front();
        }
    }

    fn avg(q: &VecDeque<f64>) -> Option<f64> {
        if q.is_empty() {
            return None;
        }
        Some(q.iter().sum::<f64>() / q.len() as f64)
    }

    /// Record a BUY on Up or Down; updates rolling average after each buy once there is ≥1 fill.
    pub fn on_buy_up(&mut self, price: f64) {
        Self::push_window(&mut self.up, price);
        self.up_count = self.up_count.saturating_add(1);
    }

    pub fn on_buy_down(&mut self, price: f64) {
        Self::push_window(&mut self.down, price);
        self.down_count = self.down_count.saturating_add(1);
    }

    pub fn to_snapshot(&self) -> WhaleSnapshot {
        WhaleSnapshot {
            slug: self.slug.clone(),
            event_slug: self.event_slug.clone(),
            title: if self.title.is_empty() {
                None
            } else {
                Some(self.title.clone())
            },
            up_bought: Self::avg(&self.up),
            down_bought: Self::avg(&self.down),
            up_buy_count: self.up_count,
            down_buy_count: self.down_count,
            updated_at_ms: Utc::now().timestamp_millis(),
        }
    }
}
