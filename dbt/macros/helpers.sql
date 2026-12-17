{# Use the folder's schema name as is (STAGING, MARTS), not "<target>_staging". #}
{% macro generate_schema_name(custom_schema_name, node) -%}
    {{ (custom_schema_name or target.schema) | trim }}
{%- endmacro %}

{# Timestamps arrive as text in a few shapes: 2026-12-17T15:39:27+00:00,
   2024-03-25T14:00:00Z, 2026-12-17T15:39+00:00. #}
{% macro to_ts(col) -%}
    coalesce(
        try_to_timestamp_tz(replace({{ col }}, 'Z', '+00:00')),
        try_to_timestamp_tz(replace({{ col }}, 'Z', '+00:00'), 'YYYY-MM-DD"T"HH24:MITZH:TZM'),
        try_to_timestamp_tz({{ col }}, 'YYYY-MM-DD HH24:MI:SS')
    )
{%- endmacro %}

{# Epoch seconds (possibly with decimals) to a timestamp. #}
{% macro epoch_ts(col) -%}
    to_timestamp_tz(try_to_number({{ col }}, 18, 3)::number(18, 0))
{%- endmacro %}

{# Keep the most recently loaded copy of each row. #}
{% macro latest(partition_by) -%}
    qualify row_number() over (partition by {{ partition_by }}
                               order by _loaded_at desc, _file desc, _file_row desc) = 1
{%- endmacro %}
