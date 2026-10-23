"""
Copyright 2025 Amazon.com, Inc. and its affiliates. All Rights Reserved.

Licensed under the Amazon Software License (the "License").
You may not use this file except in compliance with the License.
A copy of the License is located at

  https://aws.amazon.com/asl/

or in the "license" file accompanying this file. This file is distributed
on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either
express or implied. See the License for the specific language governing
permissions and limitations under the License.

Scoping controls for the SQL Query Editor.

The archive boundary is enforced by IAM: every Athena query runs with
credentials from an assumed role whose STS session policy only grants Glue
access to the archive's own Glue database. validate_sql() is an additional
application-level check that restricts the statement types the editor may run
and rejects references to other databases with a clear error message.

NOTE: api/archive/query/query_guard.py and api/archive/query-full/query_guard.py
must be kept identical.
"""

import json
import os
import re

import boto3

ATHENA_QUERY_ROLE_ARN_ENV = 'ATHENA_QUERY_ROLE_ARN'
AWS_DATA_CATALOG = 'awsdatacatalog'

STATEMENT_KIND_READ = 'read'
STATEMENT_KIND_VIEW_DDL = 'view_ddl'

READ_STATEMENT_KEYWORDS = {'SELECT', 'WITH', 'VALUES', 'SHOW', 'DESCRIBE'}

GLUE_READ_ACTIONS = [
    'glue:GetDatabase',
    'glue:GetTable',
    'glue:GetTables',
    'glue:GetPartition',
    'glue:GetPartitions',
    'glue:BatchGetPartition',
]
GLUE_VIEW_DDL_ACTIONS = [
    'glue:CreateTable',
    'glue:UpdateTable',
    'glue:DeleteTable',
]

# Keywords after which a table name is expected
TABLE_POSITION_KEYWORDS = {'FROM', 'JOIN', 'TABLE', 'VIEW', 'INTO', 'DESCRIBE'}
# Keywords that end a FROM list (comma separated table references)
FROM_LIST_TERMINATORS = {
    'WHERE', 'GROUP', 'ORDER', 'HAVING', 'LIMIT', 'OFFSET', 'FETCH', 'WINDOW',
    'UNION', 'INTERSECT', 'EXCEPT', 'ON', 'USING', 'SELECT',
}
DESCRIBE_MODIFIERS = {'FORMATTED', 'EXTENDED'}

_BARE_WORD = re.compile(r'[A-Za-z_][A-Za-z0-9_$]*')
_NUMBER = re.compile(r'[0-9]+(\.[0-9]*)?([eE][+-]?[0-9]+)?')


class QueryNotAllowedError(Exception):
    """Raised when a SQL statement is rejected by the query guard."""


# region SQL validation
def _tokenize(sql):
    """
    Split SQL into tokens, dropping comments and whitespace.
    Returns a list of (kind, value) where kind is one of
    'word' (bare identifier/keyword), 'quoted' (quoted identifier),
    'string', 'number' or 'symbol'.
    """
    tokens = []
    i = 0
    length = len(sql)
    while i < length:
        ch = sql[i]
        if ch.isspace():
            i += 1
        elif sql.startswith('--', i):
            end = sql.find('\n', i)
            i = length if end == -1 else end + 1
        elif sql.startswith('/*', i):
            end = sql.find('*/', i + 2)
            if end == -1:
                raise QueryNotAllowedError('Unterminated comment in SQL statement')
            i = end + 2
        elif ch in ('"', '`', "'"):
            # Quoted identifier or string literal; a doubled quote is an escape
            j = i + 1
            value = []
            while True:
                if j >= length:
                    raise QueryNotAllowedError('Unterminated quote in SQL statement')
                if sql[j] == ch:
                    if j + 1 < length and sql[j + 1] == ch:
                        value.append(ch)
                        j += 2
                        continue
                    break
                value.append(sql[j])
                j += 1
            tokens.append(('string' if ch == "'" else 'quoted', ''.join(value)))
            i = j + 1
        else:
            match = _BARE_WORD.match(sql, i) or _NUMBER.match(sql, i)
            if match:
                kind = 'word' if ch.isalpha() or ch == '_' else 'number'
                tokens.append((kind, match.group(0)))
                i = match.end()
            else:
                tokens.append(('symbol', ch))
                i += 1
    return tokens


def _is_keyword(token, *keywords):
    return token is not None and token[0] == 'word' and token[1].upper() in keywords


def _is_symbol(token, symbol):
    return token is not None and token[0] == 'symbol' and token[1] == symbol


def _token_at(tokens, index):
    return tokens[index] if 0 <= index < len(tokens) else None


def _read_name(tokens, index):
    """
    Read a possibly qualified name (part.part.part) starting at index.
    Returns (parts, next_index); parts is empty if no name starts at index.
    """
    parts = []
    while True:
        token = _token_at(tokens, index)
        if token is None or token[0] not in ('word', 'quoted'):
            break
        parts.append(token[1])
        index += 1
        if _is_symbol(_token_at(tokens, index), '.'):
            index += 1
        else:
            break
    return parts, index


def _check_database(name, glue_database_name):
    if name.lower() != glue_database_name.lower():
        raise QueryNotAllowedError(
            f'Access to database "{name}" is not allowed. '
            'Queries may only reference tables and views in this archive.'
        )


def _check_table_reference(parts, glue_database_name):
    """Validate the parts of a table name in table position."""
    if len(parts) <= 1:
        # Unqualified names resolve within the archive's own database
        return
    if len(parts) == 2:
        _check_database(parts[0], glue_database_name)
    elif len(parts) == 3:
        if parts[0].lower() != AWS_DATA_CATALOG:
            raise QueryNotAllowedError(
                f'Access to catalog "{parts[0]}" is not allowed.')
        _check_database(parts[1], glue_database_name)
    else:
        raise QueryNotAllowedError(
            f'Invalid table reference: {".".join(parts)}')


def _check_show_statement(tokens, glue_database_name):
    """Restrict SHOW statements to objects within the archive's database."""
    second = _token_at(tokens, 1)
    if _is_keyword(second, 'DATABASES', 'SCHEMAS', 'CATALOGS'):
        raise QueryNotAllowedError(
            'Listing databases or catalogs is not allowed.')
    if _is_keyword(second, 'TABLES', 'VIEWS'):
        # SHOW TABLES [IN|FROM database] [LIKE 'pattern']
        if _is_keyword(_token_at(tokens, 2), 'IN', 'FROM'):
            parts, _ = _read_name(tokens, 3)
            if len(parts) != 1:
                raise QueryNotAllowedError('Invalid SHOW statement.')
            _check_database(parts[0], glue_database_name)
        return
    if _is_keyword(second, 'COLUMNS'):
        # SHOW COLUMNS {IN|FROM} table [{IN|FROM} database]
        if not _is_keyword(_token_at(tokens, 2), 'IN', 'FROM'):
            raise QueryNotAllowedError('Invalid SHOW statement.')
        parts, index = _read_name(tokens, 3)
        _check_table_reference(parts, glue_database_name)
        if _is_keyword(_token_at(tokens, index), 'IN', 'FROM'):
            db_parts, _ = _read_name(tokens, index + 1)
            if len(db_parts) != 1:
                raise QueryNotAllowedError('Invalid SHOW statement.')
            _check_database(db_parts[0], glue_database_name)
        return
    if _is_keyword(second, 'PARTITIONS', 'TBLPROPERTIES'):
        parts, _ = _read_name(tokens, 2)
        _check_table_reference(parts, glue_database_name)
        return
    if _is_keyword(second, 'CREATE') and _is_keyword(_token_at(tokens, 2), 'TABLE', 'VIEW'):
        # Table name is checked by the generic TABLE/VIEW keyword handling
        return
    raise QueryNotAllowedError('This SHOW statement is not supported.')


def _check_table_references(tokens, glue_database_name):
    """
    Check every name in table position (after FROM, JOIN, TABLE, VIEW, INTO,
    DESCRIBE, or a comma in a FROM list) references the archive's database.
    FROM is only treated as a table position when a SELECT appeared at the
    same parenthesis depth, so EXTRACT(YEAR FROM x) and similar are ignored.
    """
    depth = 0
    select_depths = set()
    from_list_depths = set()
    for index, token in enumerate(tokens):
        if _is_symbol(token, '('):
            depth += 1
            continue
        if _is_symbol(token, ')'):
            select_depths.discard(depth)
            from_list_depths.discard(depth)
            depth -= 1
            continue

        name_index = None
        if _is_keyword(token, 'SELECT'):
            select_depths.add(depth)
            from_list_depths.discard(depth)
        elif _is_keyword(token, 'FROM'):
            if depth in select_depths or depth == 0:
                from_list_depths.add(depth)
                name_index = index + 1
        elif _is_keyword(token, *(TABLE_POSITION_KEYWORDS - {'FROM'})):
            name_index = index + 1
        elif _is_keyword(token, *FROM_LIST_TERMINATORS):
            from_list_depths.discard(depth)
        elif _is_symbol(token, ',') and depth in from_list_depths:
            name_index = index + 1

        if name_index is None:
            continue
        # Skip optional modifiers between the keyword and the name
        while True:
            next_token = _token_at(tokens, name_index)
            if _is_keyword(next_token, 'IF', 'NOT', 'EXISTS', *DESCRIBE_MODIFIERS):
                name_index += 1
            else:
                break
        parts, next_index = _read_name(tokens, name_index)
        if not parts or _is_symbol(_token_at(tokens, next_index), '('):
            # Subquery, or a table function such as UNNEST(...)
            continue
        _check_table_reference(parts, glue_database_name)


def validate_sql(sql_statement, glue_database_name):
    """
    Validate a SQL statement for the query editor.

    Allowed: a single SELECT / WITH / VALUES / SHOW / DESCRIBE statement, or
    CREATE [OR REPLACE] VIEW / DROP VIEW. Every table reference must resolve to
    the archive's own Glue database.

    Returns STATEMENT_KIND_READ or STATEMENT_KIND_VIEW_DDL.
    Raises QueryNotAllowedError if the statement is not allowed.
    """
    if not isinstance(sql_statement, str) or not sql_statement.strip():
        raise QueryNotAllowedError('SQL statement is required.')

    tokens = _tokenize(sql_statement)
    while tokens and _is_symbol(tokens[-1], ';'):
        tokens.pop()
    if not tokens:
        raise QueryNotAllowedError('SQL statement is required.')
    if any(_is_symbol(token, ';') for token in tokens):
        raise QueryNotAllowedError('Only a single SQL statement is allowed.')

    # Queries may start with parentheses, e.g. (SELECT ...) UNION (SELECT ...)
    first_index = 0
    while _is_symbol(_token_at(tokens, first_index), '('):
        first_index += 1
    first = _token_at(tokens, first_index)
    first_keyword = first[1].upper() if first and first[0] == 'word' else ''

    if first_keyword in READ_STATEMENT_KEYWORDS:
        kind = STATEMENT_KIND_READ
        if first_keyword == 'SHOW':
            _check_show_statement(tokens, glue_database_name)
    elif first_keyword == 'CREATE' and first_index == 0:
        index = 1
        if _is_keyword(_token_at(tokens, 1), 'OR') and _is_keyword(_token_at(tokens, 2), 'REPLACE'):
            index = 3
        if not _is_keyword(_token_at(tokens, index), 'VIEW'):
            raise QueryNotAllowedError(
                'Only CREATE VIEW statements are allowed.')
        kind = STATEMENT_KIND_VIEW_DDL
    elif first_keyword == 'DROP' and first_index == 0:
        if not _is_keyword(_token_at(tokens, 1), 'VIEW'):
            raise QueryNotAllowedError('Only DROP VIEW statements are allowed.')
        kind = STATEMENT_KIND_VIEW_DDL
    else:
        raise QueryNotAllowedError(
            'Statement type not allowed. Only SELECT, WITH, VALUES, SHOW, '
            'DESCRIBE, CREATE VIEW and DROP VIEW statements are supported.'
        )

    _check_table_references(tokens, glue_database_name)
    return kind
# endregion


# region Scoped credentials
def _glue_name_variants(name):
    # Glue stores names in lower case; include the original in case it differs
    return sorted({name, name.lower()})


def build_session_policy(partition, region, account_id, glue_database_name, allow_view_ddl=False):
    """
    STS session policy limiting Glue access to a single archive database.
    The effective permissions are the intersection of this policy and the
    query role's own policy, which bounds the non-Glue (Athena/S3) access.
    """
    if re.search(r'[*?$]', glue_database_name):
        raise QueryNotAllowedError('Invalid archive database name.')

    glue_arn = f'arn:{partition}:glue:{region}:{account_id}'
    resources = [f'{glue_arn}:catalog']
    for name in _glue_name_variants(glue_database_name):
        resources.append(f'{glue_arn}:database/{name}')
        resources.append(f'{glue_arn}:table/{name}/*')

    actions = list(GLUE_READ_ACTIONS)
    if allow_view_ddl:
        actions.extend(GLUE_VIEW_DDL_ACTIONS)

    return {
        'Version': '2012-10-17',
        'Statement': [
            {'Effect': 'Allow', 'NotAction': 'glue:*', 'Resource': '*'},
            {'Effect': 'Allow', 'Action': actions, 'Resource': resources},
        ],
    }


def get_scoped_session(archive_id, glue_database_name, allow_view_ddl=False):
    """
    Assume the Athena query role with a session policy scoped to the
    archive's Glue database and return a boto3 session for it.
    """
    role_arn = os.environ[ATHENA_QUERY_ROLE_ARN_ENV]
    # arn:{partition}:iam::{account_id}:role/{name}
    arn_parts = role_arn.split(':')
    partition, account_id = arn_parts[1], arn_parts[4]
    region = os.environ.get('AWS_REGION') or boto3.session.Session().region_name

    policy = build_session_policy(
        partition, region, account_id, glue_database_name, allow_view_ddl)
    session_name = re.sub(r'[^\w+=,.@-]', '', f'sdas-query-{archive_id}')[:64]

    credentials = boto3.client('sts').assume_role(
        RoleArn=role_arn,
        RoleSessionName=session_name,
        Policy=json.dumps(policy, separators=(',', ':')),
        DurationSeconds=900,
    )['Credentials']

    return boto3.session.Session(
        aws_access_key_id=credentials['AccessKeyId'],
        aws_secret_access_key=credentials['SecretAccessKey'],
        aws_session_token=credentials['SessionToken'],
        region_name=region,
    )
# endregion
