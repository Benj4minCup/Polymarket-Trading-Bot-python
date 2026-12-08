//! Optional V2 [`builder`] field on CLOB orders (Builder Program attribution).

use polymarket_client_sdk_v2::auth::Kind as SdkAuthKind;
use polymarket_client_sdk_v2::clob::order_builder::OrderBuilder;
use polymarket_client_sdk_v2::types::B256;

#[inline]
pub fn attach_optional_polymarket_builder_code<OrderKind, K: SdkAuthKind>(
    code: Option<B256>,
    builder: OrderBuilder<OrderKind, K>,
) -> OrderBuilder<OrderKind, K> {
    match code {
        Some(c) => builder.builder_code(c),
        None => builder,
    }
}
