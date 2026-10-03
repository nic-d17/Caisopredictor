{# The settlement-ledger contract shared by the three books. Each int_ledger__<book> model
   must return exactly these columns; fct_settlement_hourly unions them by name. #}
{% macro ledger_columns() %}
    {{ return([
        ("book", "varchar"),
        ("strategy_id", "varchar"),
        ("asset_id", "varchar"),
        ("forecast_source", "varchar"),
        ("node", "varchar"),
        ("ts_utc", "timestamptz"),
        ("charge_type", "varchar"),
        ("leg", "varchar"),
        ("energy_mwh", "double"),
        ("price_usd_mwh", "double"),
        ("amount_usd", "double"),
        ("is_cash", "boolean"),
        ("price_status", "varchar"),
    ]) }}
{% endmacro %}

{# Zero-row relation with the ledger columns: lets the unified ledger build before a book exists. #}
{% macro ledger_stub() %}
select
    {%- for name, dtype in ledger_columns() %}
    cast(null as {{ dtype }}) as {{ name }}{{ "," if not loop.last }}
    {%- endfor %}
where false
{% endmacro %}
