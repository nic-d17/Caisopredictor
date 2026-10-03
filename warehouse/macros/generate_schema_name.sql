{# Use the custom schema verbatim (seeds, staging, intermediate, marts) instead of dbt's
   default <target.schema>_<custom>. One warehouse file, one developer: no prefix needed. #}
{% macro generate_schema_name(custom_schema_name, node) -%}
    {%- if custom_schema_name is none -%}
        {{ target.schema }}
    {%- else -%}
        {{ custom_schema_name | trim }}
    {%- endif -%}
{%- endmacro %}
