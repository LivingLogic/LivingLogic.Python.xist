# -*- coding: utf-8 -*-
# cython: language_level=3, always_allow_keywords=True

## Copyright 2019 by LivingLogic AG, Bayreuth/Germany
## Copyright 2019 by Walter Dörwald
##
## All Rights Reserved
##
## See ll/xist/__init__.py for the license


"""
:mod:`!ll.postsql` contains utilities for working with Postgres__:

*	It allows calling procedures and functions with keyword arguments (via the
	classes :class:`Procedure` and :class:`Function`).

*	The default cursor class will return results a named tuples.

*	The :class:`Connection` class provides methods for iterating through the
	database metadata. The objects in the database are returned as instances
	of subclasses of :class:`Object` (see there for how these objects work).

*	Importing this module adds support for URLs with the scheme ``postgres`` to
	:mod:`ll.url`. Examples of these URLs are::

		postgres://user:pwd@db/
		postgres://user:pwd@db/view/
		postgres://user:pwd@db/view/USER_TABLES.sql
		postgres://sys:pwd:sysdba@db/

__ https://www.postgresql.org/
"""

import re, datetime, collections, errno
from collections import abc
from string import templatelib

import psycopg
from psycopg import rows, errors

from ll import misc, url as url_


__docformat__ = "reStructuredText"


bigbang = datetime.datetime(1970, 1, 1, 0, 0, 0) # timestamp for Postgres "directories"


###
### Typing stuff
###

from typing import *


###
### Exceptions
###

class SQLObjectNotFoundError(IOError):
	def __init__(self, obj):
		super().__init__(errno.ENOENT, f"no such {obj.type}: {obj.name}")
		self.obj = obj


class SQLObjectAmbiguousError(LookupError):
	def __init__(self, obj):
		super().__init__(f"{obj.type} name {obj.name} is not unique")
		self.obj = obj


class SQLTypeUnknownError(TypeError):
	def __init__(self, type):
		super().__init__(f"Database type {type!r} unknown")


###
### Helper classes and functions
###


def split_comma(sql):
	result = []
	instring = 0
	inparens = 0

	startpos = 0
	for (pos, c) in enumerate(sql):
		if c == "," and not instring and not inparens:
			if pos != startpos:
				result.append(sql[startpos:pos].strip())
			startpos = pos+1
		elif instring == 1:
			if c == "'":
				instring = 2
		elif instring == 2:
			instring = 1 if c == "'" else 0
		elif c == "(":
			inparens += 1
		elif c == ")":
			inparens -= 1
	if startpos < len(sql):
		result.append(sql[startpos:].strip())
	return result


def sqlstr(s):
	s = s.replace("'", "''")
	return f"'{s}'"


def _join(sep, templates):
	"""
	Join the template strings in ``templates`` with ``sep`` between them.
	"""
	result = t""
	for (i, template) in enumerate(templates):
		if i:
			result += sep
		result += template
	return result


class _SQL:
	"""
	Helper class for constructing SQL queries.

	All parts of the query must be template strings. Values interpolated into
	these template strings will be passed to the database as query parameters.
	"""

	def __init__(self, select=None, from_=None, join=None, leftjoin=None, where=None, orderby=None):
		self.selects = []
		self.froms = []
		self.joins = []
		self.leftjoins = []
		self.wheres = []
		self.orderbys = []
		if select is not None:
			if isinstance(select, templatelib.Template):
				self.selects.append(select)
			else:
				self.selects.extend(select)
		if from_ is not None:
			if isinstance(from_, templatelib.Template):
				self.froms.append(from_)
			else:
				self.froms.extend(from_)
		if join is not None:
			if isinstance(join, templatelib.Template):
				self.joins.append(join)
			else:
				self.joins.extend(join)
		if leftjoin is not None:
			if isinstance(leftjoin, templatelib.Template):
				self.leftjoins.append(leftjoin)
			else:
				self.leftjoins.extend(leftjoin)
		if where is not None:
			if isinstance(where, templatelib.Template):
				self.wheres.append(where)
			else:
				self.wheres.extend(where)
		if orderby is not None:
			if isinstance(orderby, templatelib.Template):
				self.orderbys.append(orderby)
			else:
				self.orderbys.extend(orderby)

	def template(self):
		"""
		Return the complete query as a template string.
		"""
		selects = _join(t", ", self.selects)
		froms = _join(t", ", self.froms)
		query = t"select {selects:q} from {froms:q}"
		for join in self.joins:
			query += t" join {join:q}"
		for join in self.leftjoins:
			query += t" left outer join {join:q}"
		if self.wheres:
			wheres = _join(t" and ", [t"({where:q})" for where in self.wheres])
			query += t" where {wheres:q}"
		if self.orderbys:
			orderbys = _join(t", ", self.orderbys)
			query += t" order by {orderbys:q}"
		return query

	def execute(self, cursor):
		cursor.execute(self.template())
		return cursor

	def select(self, *expressions):
		self.selects.extend(expressions)
		return self

	def from_(self, *froms):
		self.froms.extend(froms)
		return self

	def join(self, *joins):
		self.joins.extend(joins)
		return self

	def left_outer_join(self, *joins):
		self.leftjoins.extend(joins)
		return self

	def where(self, *wheres):
		self.wheres.extend(wheres)
		return self

	def order_by(self, *orderbys):
		self.orderbys.extend(orderbys)
		return self


_identifier_unquoted = re.compile("[a-z_][a-z0-9_]*")

_identifier_part = re.compile("""
	"(?P<quoted>(?:[^"]|"")+)"
	|
	(?P<unquoted>[^\\W\\d][\\w$]*)
""", re.VERBOSE)

_identifier_fold = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")

# The key words of Postgres 18 that must be quoted to be usable as an identifier
# (i.e. all that are not "unreserved"), from
# ``select word from pg_get_keywords() where catcode != 'U' order by word``
_keywords = frozenset("""
	all analyse analyze and any array as asc asymmetric authorization between
	bigint binary bit boolean both case cast char character check coalesce
	collate collation column concurrently constraint create cross
	current_catalog current_date current_role current_schema current_time
	current_timestamp current_user dec decimal default deferrable desc distinct
	do else end except exists extract false fetch float for foreign freeze from
	full grant greatest group grouping having ilike in initially inner inout int
	integer intersect interval into is isnull join json json_array json_arrayagg
	json_exists json_object json_objectagg json_query json_scalar json_serialize
	json_table json_value lateral leading least left like limit localtime
	localtimestamp merge_action national natural nchar none normalize not
	notnull null nullif numeric offset on only or order out outer overlaps
	overlay placing position precision primary real references returning right
	row select session_user setof similar smallint some substring symmetric
	system_user table tablesample then time timestamp to trailing treat trim
	true union unique user using values varchar variadic verbose when where
	window with xmlattributes xmlconcat xmlelement xmlexists xmlforest
	xmlnamespaces xmlparse xmlpi xmlroot xmlserialize xmltable
""".split())


def quote(identifier):
	"""
	Return ``identifier`` in SQL syntax.

	``identifier`` will be put into double quotes if Postgres wouldn't
	recognize it as the same identifier without them, e.g. ``foo_bar`` will be
	returned unchanged, but ``Foo.Bar`` will be returned as ``"Foo.Bar"`` and
	the key word ``select`` as ``"select"``. This is the same rule that the
	Postgres function ``quote_ident()`` uses.
	"""
	if _identifier_unquoted.fullmatch(identifier) and identifier not in _keywords:
		return identifier
	identifier = identifier.replace('"', '""')
	return f'"{identifier}"'


def joinname(names):
	"""
	Return the qualified name in SQL syntax for the name parts ``names``.

	For example ``joinname(("foo", "Bar"))`` returns ``foo."Bar"``.
	"""
	return ".".join(quote(name) for name in names)


def splitname(name):
	"""
	Split the qualified name ``name`` in SQL syntax into its parts.

	This is the inverse operation of :func:`joinname`. As in SQL, parts that
	are not quoted will be converted to lowercase, e.g. ``splitname('Foo."Bar"')``
	returns ``["foo", "Bar"]``.
	"""
	names = []
	pos = 0
	while True:
		match = _identifier_part.match(name, pos)
		if match is None:
			raise ValueError(f"malformed name {name!r}")
		quoted = match.group("quoted")
		if quoted is not None:
			names.append(quoted.replace('""', '"'))
		else:
			# Postgres only folds ASCII letters
			names.append(match.group("unquoted").translate(_identifier_fold))
		pos = match.end()
		if pos == len(name):
			return names
		if name[pos] != ".":
			raise ValueError(f"malformed name {name!r}")
		pos += 1


def _splitargtypes(name, args):
	"""
	Split the argument list ``args`` of a routine into the type names.

	``name`` is the complete name of the routine (for error messages). For the
	format of the result see :class:`CallableObject`.
	"""
	argtypes = []
	argtype = []
	quoted = False
	parens = 0
	for c in args:
		if quoted:
			argtype.append(c)
			if c == '"':
				quoted = False
		elif c == '"':
			argtype.append(c)
			quoted = True
		elif c == "," and not parens:
			argtypes.append("".join(argtype).strip())
			argtype = []
		elif c.isspace():
			if argtype and argtype[-1] != " ":
				argtype.append(" ")
		else:
			if c == "(":
				parens += 1
			elif c == ")":
				parens -= 1
			# Postgres only folds ASCII letters
			argtype.append(c.translate(_identifier_fold))
	if quoted or parens:
		raise ValueError(f"malformed name {name!r}")
	argtype = "".join(argtype).strip()
	if argtypes or argtype:
		argtypes.append(argtype)
	if not all(argtypes):
		raise ValueError(f"malformed name {name!r}")
	return tuple(argtypes)


def _splitcallablename(name):
	"""
	Split the name ``name`` of a routine in SQL syntax into its parts.

	For the format of ``name`` and the result see :class:`CallableObject`.
	"""
	quoted = False
	for (pos, c) in enumerate(name):
		if c == '"':
			quoted = not quoted
		elif c == "(" and not quoted:
			if not name.endswith(")"):
				raise ValueError(f"malformed name {name!r}")
			return [*splitname(name[:pos].rstrip()), _splitargtypes(name, name[pos+1:-1])]
	return splitname(name)


# The types of the input arguments of the routine ``p`` (from ``pg_proc``) as
# an array of type names (for the format see :class:`CallableObject`)
_proargtypes = t"""
	array(
		select
			case
				when atn.nspname != 'pg_catalog' and pg_catalog.pg_type_is_visible(at.oid) then quote_ident(atn.nspname) || '.'
				else ''
			end || pg_catalog.format_type(at.oid, null)
		from
			unnest(p.proargtypes::oid[]) with ordinality as ao(oid, pos)
		join
			pg_catalog.pg_type at on at.oid = ao.oid
		join
			pg_catalog.pg_namespace atn on atn.oid = at.typnamespace
		order by
			ao.pos
	)
"""


def _where_nsp_internal(sql, internal):
	if internal is not None:
		if internal:
			sql.where(t"n.nspname like 'pg_%' or n.nspname = 'information_schema'")
		else:
			sql.where(t"n.nspname not like 'pg_%'", t"n.nspname != 'information_schema'")


def _where(sql, field, value, orderby=None):
	if value is not None:
		if isinstance(value, str):
			sql.where(t"{field:q} = {value}")
			return
		else:
			sql.where(t"{field:q} = any({value})")
	sql.order_by(orderby or field)


def _schemaquery(*fields, nsp=None, internal=None):
	sql = _SQL(
		select=fields,
		from_=t"pg_catalog.pg_namespace n"
	)
	_where_nsp_internal(sql, internal)
	_where(sql, t"n.nspname", nsp)
	return sql


def _domainquery(*fields, nsp=None, domain=None, internal=None):
	sql = _SQL(
		select=fields,
		from_=t"pg_catalog.pg_namespace n",
		join=t"pg_catalog.pg_type t on n.oid = t.typnamespace",
		where=t"t.typtype = 'd'",
	)
	_where_nsp_internal(sql, internal)
	_where(sql, t"n.nspname", nsp)
	_where(sql, t"t.typname", domain)
	return sql


def _relquery(*fields, relkind, nsp=None, rel=None, internal=None):
	sql = _SQL(
		select=fields,
		from_=t"pg_catalog.pg_namespace n",
		join=t"pg_catalog.pg_class r on n.oid = r.relnamespace",
		where=(t"r.relkind = {relkind}", ),
	)
	_where_nsp_internal(sql, internal)
	_where(sql, t"n.nspname", nsp)
	_where(sql, t"r.relname", rel)
	return sql


def _proquery(*fields, prokind, nsp=None, pro=None, lan=False, internal=None):
	sql = _SQL(
		select=fields,
		from_=t"pg_catalog.pg_namespace n",
		join=t"pg_catalog.pg_proc p on n.oid = p.pronamespace",
	)
	if lan:
		sql.join(t"pg_catalog.pg_language l on p.prolang = l.oid")
	if prokind is not None:
		if isinstance(prokind, str):
			sql.where(t"p.prokind = {prokind}")
		else:
			sql.where(t"p.prokind = any({prokind})")
	_where_nsp_internal(sql, internal)
	_where(sql, t"n.nspname", nsp)
	_where(sql, t"p.proname", pro)
	return sql


def _indquery(*fields, nsp=None, rel=None, ind=None, internal=None):
	sql = _SQL(
		select=fields,
		from_=t"pg_catalog.pg_namespace n",
		join=(
			t"pg_catalog.pg_class c on n.oid = c.relnamespace",
			t"pg_catalog.pg_index i on c.oid = i.indexrelid",
		),
		where=t"not i.indisprimary",
	)
	_where_nsp_internal(sql, internal)
	_where(sql, t"n.nspname", nsp)
	if rel is not None:
		sql.join(t"pg_catalog.pg_class ct on i.indrelid = ct.oid")
		_where(sql, t"ct.relname", rel)
	_where(sql, t"c.relname", ind)
	return sql


def _attquery(*fields, relkind, nsp=None, rel=None, att=None, internal=None):
	sql = _SQL(
		select=fields,
		from_=t"pg_catalog.pg_namespace n",
		join=(
			t"pg_catalog.pg_class c on n.oid = c.relnamespace",
			t"pg_catalog.pg_attribute a on c.oid = a.attrelid",
		),
		where=(
			t"a.attnum > 0",
			t"not a.attisdropped",
			t"c.relkind = {relkind}",
		)
	)
	_where_nsp_internal(sql, internal)
	_where(sql, t"n.nspname", nsp)
	_where(sql, t"c.relname", rel)
	_where(sql, t"a.attname", att, t"a.attnum")
	return sql


def _tgquery(*fields, nsp=None, rel=None, tg=None, internal=None):
	sql = _SQL(
		select=fields,
		from_=t"pg_catalog.pg_namespace n",
		join=(
			t"pg_catalog.pg_class c on n.oid = c.relnamespace",
			t"pg_catalog.pg_trigger t on c.oid = t.tgrelid",
		),
		where=t"not t.tgisinternal"
	)
	_where_nsp_internal(sql, internal)
	_where(sql, t"n.nspname", nsp)
	_where(sql, t"c.relname", rel)
	_where(sql, t"t.tgname", tg)
	return sql


def _conquery(*fields, contype=None, nsp=None, rel=None, con=None, internal=None):
	sql = _SQL(
		select=fields,
		from_=t"pg_catalog.pg_namespace n",
		join=(
			t"pg_catalog.pg_constraint c on c.connamespace = n.oid",
			t"pg_catalog.pg_class r on c.conrelid = r.oid",
		)
	)
	if contype is not None:
		if isinstance(contype, str):
			sql.where(t"c.contype = {contype}")
		else:
			sql.where(t"c.contype = any({contype})")
	_where_nsp_internal(sql, internal)
	_where(sql, t"n.nspname", nsp)
	_where(sql, t"r.relname", rel)
	_where(sql, t"c.conname", con)
	return sql


###
### :mod:ll.postsql` version of connections and cursors
###

class Connection(psycopg.Connection):
	def __repr__(self):
		parts = []
		parts.append(f"dsn={self.dsn!r}")
		parts.append(f"state={self.state}")
		parts.append(f"status={self.info.status.name}")
		parts.append(f"transaction_status={self.info.transaction_status.name}")
		parts.append(f"server_version={self.server_version}")
		return f"<{self.__class__.__module__}.{self.__class__.__qualname__} {' '.join(parts)} at {id(self):#x}>"

	def __str__(self):
		return repr(self)

	def _repr_pretty_(self, p, cycle):
		prefix = f"<{self.__class__.__module__}.{self.__class__.__qualname__}"
		suffix = ">"

		if cycle:
			p.text(f"{prefix} ... {suffix}")
		else:
			with p.group(4, prefix, suffix):
				p.breakable()
				p.text(f"dsn={self.dsn!r}")

				p.breakable()
				p.text(f"state={self.state}")

				p.breakable()
				p.text(f"status={self.info.status.name}")

				p.breakable()
				p.text(f"transaction_status={self.info.transaction_status.name}")

				p.breakable()
				p.text(f"server_version={self.server_version!r}")

				p.breakable()
				p.text(f"encoding={self.info.encoding!r}")

				if self.info.error_message:
					p.breakable()
					p.text(f"error_message={self.info.error_message!r}")

				p.breakable()
				p.text(f"at {id(self):#x}")

	@property
	def dsn(self):
		return self.info.dsn

	@property
	def state(self):
		if self.broken:
			return "BROKEN"
		elif self.closed:
			return "CLOSED"
		else:
			return "OPEN"

	@property
	def server_version(self):
		sv = self.info.server_version
		if sv >= 100000:
			sv = str(sv)
			return f"{sv[:2]}.{sv[-2:].lstrip('0')}"
		else:
			sv = str(sv)
			return f"{sv[:2]}.{sv[2:-2].lstrip('0')}.{sv[-2:].lstrip('0')}"

	def schemas(self, cursor=None, schema=None, internal=False):
		query = _schemaquery(
			t"nspname",
			nsp=schema,
			internal=internal,
		)
		for r in query.execute(cursor or self.cursor()):
			yield Schema((r.nspname,), self)

	def domains(self, cursor=None, schema=None, name=None, internal=False):
		query = _domainquery(
			t"n.nspname", t"t.typname",
			nsp=schema,
			domain=name,
			internal=internal,
		)
		for r in query.execute(cursor or self.cursor()):
			yield Domain((r.nspname, r.typname), self)

	def tables(self, cursor=None, schema=None, name=None, internal=False):
		query = _relquery(
			t"n.nspname", t"r.relname",
			relkind="r",
			nsp=schema,
			rel=name,
			internal=internal,
		)
		for r in query.execute(cursor or self.cursor()):
			yield Table((r.nspname, r.relname), self)

	def table_columns(self, cursor=None, schema=None, tablename=None, columnname=None, internal=False):
		query = _attquery(
			t"n.nspname", t"c.relname", t"a.attname",
			relkind="r",
			nsp=schema,
			rel=tablename,
			att=columnname,
			internal=internal,
		)
		for r in query.execute(cursor or self.cursor()):
			yield Table.Column((r.nspname, r.relname, r.attname), self)

	def indexes(self, cursor=None, schema=None, tablename=None, indexname=None, internal=False):
		query = _indquery(
			t"n.nspname", t"c.relname",
			nsp=schema,
			rel=tablename,
			ind=indexname,
			internal=internal,
		)
		for r in query.execute(cursor or self.cursor()):
			yield Index((r.nspname, r.relname), self)

	def triggers(self, cursor=None, schema=None, tablename=None, triggername=None, internal=False):
		query = _tgquery(
			t"n.nspname", t"c.relname", t"t.tgname",
			nsp=schema,
			rel=tablename,
			tg=triggername,
			internal=internal,
		)
		for r in query.execute(cursor or self.cursor()):
			yield Trigger((r.nspname, r.relname, r.tgname), self)

	def pks(self, cursor=None, schema=None, tablename=None, conname=None, internal=False):
		query = _conquery(
			t"n.nspname", t"r.relname", t"c.conname",
			contype="p",
			nsp=schema,
			rel=tablename,
			con=conname,
			internal=internal,
		)
		for r in query.execute(cursor or self.cursor()):
			yield PrimaryKey((r.nspname, r.relname, r.conname), self)

	def fks(self, cursor=None, schema=None, tablename=None, conname=None, internal=False):
		query = _conquery(
			t"n.nspname", t"r.relname", t"c.conname",
			contype="f",
			nsp=schema,
			rel=tablename,
			con=conname,
			internal=internal,
		)
		for r in query.execute(cursor or self.cursor()):
			yield ForeignKey((r.nspname, r.relname, r.conname), self)

	def unique_constraints(self, cursor=None, schema=None, tablename=None, conname=None, internal=False):
		query = _conquery(
			t"n.nspname", t"r.relname", t"c.conname",
			contype="u",
			nsp=schema,
			rel=tablename,
			con=conname,
			internal=internal,
		)
		for r in query.execute(cursor or self.cursor()):
			yield UniqueConstraint((r.nspname, r.relname, r.conname), self)

	def check_constraints(self, cursor=None, schema=None, tablename=None, conname=None, internal=False):
		query = _conquery(
			t"n.nspname", t"r.relname", t"c.conname",
			contype="c",
			nsp=schema,
			rel=tablename,
			con=conname,
			internal=internal,
		)
		for r in query.execute(cursor or self.cursor()):
			yield CheckConstraint((r.nspname, r.relname, r.conname), self)

	def constraints(self, cursor=None, schema=None, tablename=None, conname=None, internal=False):
		query = _conquery(
			t"c.contype",
			t"n.nspname", t"r.relname", t"c.conname",
			contype=list(Constraint.types),
			nsp=schema,
			rel=tablename,
			con=conname,
			internal=internal,
		)
		for r in query.execute(cursor or self.cursor()):
			type = Constraint.types[r.contype]
			yield type((r.nspname, r.relname, r.conname), self)

	def views(self, cursor=None, schema=None, name=None, internal=False):
		query = _relquery(
			t"n.nspname", t"r.relname",
			relkind="v",
			nsp=schema,
			rel=name,
			internal=internal,
		)
		for r in query.execute(cursor or self.cursor()):
			yield View((r.nspname, r.relname), self)

	def view_columns(self, cursor=None, schema=None, viewname=None, columnname=None, internal=False):
		query = _attquery(
			t"n.nspname", t"c.relname", t"a.attname",
			relkind="v",
			nsp=schema,
			rel=viewname,
			att=columnname,
			internal=internal,
		)
		for r in query.execute(cursor or self.cursor()):
			yield View.Column((r.nspname, r.relname, r.attname), self)

	def mviews(self, cursor=None, schema=None, name=None, internal=False):
		query = _relquery(
			t"n.nspname", t"r.relname",
			relkind="m",
			nsp=schema,
			rel=name,
			internal=internal,
		)
		for r in query.execute(cursor or self.cursor()):
			yield MaterializedView((r.nspname, r.relname), self)

	def mview_columns(self, cursor=None, schema=None, viewname=None, columnname=None, internal=False):
		query = _attquery(
			t"n.nspname", t"c.relname", t"a.attname",
			relkind="m",
			nsp=schema,
			rel=viewname,
			att=columnname,
			internal=internal,
		)
		for r in query.execute(cursor or self.cursor()):
			yield MaterializedView.Column((r.nspname, r.relname, r.attname), self)

	def sequences(self, cursor=None, schema=None, name=None, internal=False):
		query = _relquery(
			t"n.nspname", t"r.relname",
			relkind="S",
			nsp=schema,
			rel=name,
			internal=internal,
		)
		for r in query.execute(cursor or self.cursor()):
			yield Sequence((r.nspname, r.relname), self)

	def callables(self, cursor=None, schema=None, name=None, internal=False):
		query = _proquery(
			t"p.prokind", t"n.nspname", t"p.proname", t"{_proargtypes:q} as argtypes",
			prokind=["f", "p"],
			nsp=schema,
			pro=name,
			internal=internal,
		)
		query.order_by(t"argtypes")
		for r in query.execute(cursor or self.cursor()):
			type = CallableObject.types[r.prokind]
			yield type((r.nspname, r.proname, r.argtypes), self)

	def procedures(self, cursor=None, schema=None, name=None, internal=False):
		query = _proquery(
			t"n.nspname", t"p.proname", t"{_proargtypes:q} as argtypes",
			prokind="p",
			nsp=schema,
			pro=name,
			internal=internal,
		)
		query.order_by(t"argtypes")
		for r in query.execute(cursor or self.cursor()):
			yield Procedure((r.nspname, r.proname, r.argtypes), self)

	def functions(self, cursor=None, schema=None, name=None, internal=False):
		query = _proquery(
			t"n.nspname", t"p.proname", t"{_proargtypes:q} as argtypes",
			prokind="f",
			nsp=schema,
			pro=name,
			internal=internal,
		)
		query.order_by(t"argtypes")
		for r in query.execute(cursor or self.cursor()):
			yield Function((r.nspname, r.proname, r.argtypes), self)

	def objects(self):
		done = set()
		for schema in self.schemas():
			yield schema
			yield from schema.referencedbyall()

	def object_from_identity(self, type, names, argtypes, typtype, contype):
		"""
		Return the object for an object identity.

		``type`` and ``names`` are the type and the name parts of the object as
		returned by the Postgres function ``pg_identify_object_as_address()``.
		For routines ``argtypes`` must be the types of the arguments (see
		:class:`CallableObject`), for types ``typtype`` must be the kind of type
		(``pg_type.typtype``) and for constraints ``contype`` must be the kind
		of constraint (``pg_constraint.contype``). For other objects those
		arguments must be :const:`None`.

		If there's no class for this type of object a
		:exc:`SQLTypeUnknownError` is raised.
		"""
		if type == "table constraint":
			class_ = Constraint.types.get(contype)
		elif type == "type":
			if typtype == "d":
				# For types Postgres returns the complete name as one item in SQL syntax
				return Domain(names[0], self)
			class_ = None
		else:
			class_ = _identitytypes.get(type)
		if class_ is None:
			raise SQLTypeUnknownError(type)
		if argtypes is not None:
			names = (*names, argtypes)
		return class_(names, self)

	def object_named(self, name):
		raise NotImplementedError


class Record(tuple, abc.Mapping):
	"""
	A :class:`Record` is a subclass of :class:`tuple` that is used for storing
	results of database fetches and procedure and function calls. Both item and
	attribute access (i.e. :meth:`__getitem__` and :meth:`__getattr__`) are
	available. Field names are case insensitive.
	"""

	def __new__(cls, index2name, name2index, values):
		record = tuple.__new__(cls, values)
		record._index2name = index2name
		record._name2index = name2index
		return record

	def __getitem__(self, arg):
		if isinstance(arg, str):
			arg = self._name2index[arg.lower()]
		return tuple.__getitem__(self, arg)

	def __getattr__(self, name):
		try:
			index = self._name2index[name.lower()]
		except KeyError:
			raise AttributeError(f"{self.__class__.__module__}.{self.__class__.__qualname__} object has no attribute {name!r}")
		return tuple.__getitem__(self, index)

	def ul4_getattr(self, name):
		return getattr(self, name)

	def ul4_hasattr(self, name):
		return name.lower() in self._name2index

	def get(self, name, default=None):
		"""
		Return the value for the field named ``name``. If this field doesn't
		exist in ``self``, return ``default`` instead.
		"""
		try:
			index = self._name2index[name.lower()]
		except KeyError:
			return default
		return tuple.__getitem__(self, index)

	def __contains__(self, name):
		return name.lower() in self._name2index

	def keys(self):
		"""
		Return an iterator over field names.
		"""
		return iter(self._index2name)

	def items(self):
		"""
		Return an iterator over (field name, field value) tuples.
		"""
		for (index, key) in enumerate(self._index2name):
			yield (key, tuple.__getitem__(self, index))

	def replace(self, **kwargs):
		"""
		Return a new :class:`Record` with the same fields as ``self``, except
		for those fields given new values by whichever keyword arguments are
		specified.
		"""
		values = list(self)
		for (key, value) in kwargs.items():
			values[self._name2index[key.lower()]] = value
		return self.__class__(self._index2name, self._name2index, values)

	def __repr__(self):
		items = ", ".join(f"{key}={value!r}" for (key, value) in self.items())
		return f"<{self.__class__.__module__}.{self.__class__.__qualname__} {items} at {id(self):#x}>"

	def _repr_pretty_(self, p, cycle):
		prefix = f"<{self.__class__.__module__}.{self.__class__.__qualname__}"
		suffix = f"at {id(self):#x}"

		if cycle:
			p.text(f"{prefix} ... {suffix}>")
		else:
			with p.group(4, prefix, ">"):
				for (key, value) in self.items():
					p.breakable()
					p.text(f"{key}=")
					p.pretty(value)
				p.breakable()
				p.text(suffix)


class RecordFactory:
	def __init__(self, cursor: psycopg.Cursor[Dict[str, Any]]):
		if cursor.description is None:
			self.index2name = None
			self.name2index = None
		else:
			self.index2name = []
			self.name2index = {}
			for (i, col) in enumerate(cursor.description):
				colname = col.name.lower()
				self.index2name.append(colname)
				self.name2index[colname] = i

	def __call__(self, values: Sequence[Any]) -> Record:
		if self.index2name is None:
			raise errors.InterfaceError("the cursor doesn't have a result")
		return Record(self.index2name, self.name2index, values)


def connect(conninfo, **kwargs):
	return Connection.connect(conninfo, row_factory=RecordFactory, **kwargs)


###
### Classes for all types of objects in a Postgres database
###

class Object:
	"""
	Base class of all objects in a Postgres database.

	An :class:`!Object` is only the name of a database object. It doesn't
	contain any information about the object itself, and it doesn't even know
	whether the object exists. All this information is fetched from the
	database by the methods of the object (e.g. :meth:`exists` or
	:meth:`createsql`), so these methods need a database connection.

	So an object is identified by its class and :attr:`names`, a named tuple
	containing the parts of its qualified name exactly as they are stored in
	the database (e.g. ``("my_schema", "Order")``). :attr:`name` is this name
	in SQL syntax, i.e. with the parts that need it quoted (see :func:`quote`),
	e.g. ``my_schema."Order"``. Two objects are equal if their class and their
	:attr:`names` are equal.

	As an object is just a name, it can be used with several databases. For
	this every method that accesses the database has an argument
	``connection``. For example this compares the definition of a table in two
	databases::

		table = postsql.Table(("my_schema", "my_table"))
		table.createsql(db1) == table.createsql(db2)

	However most of the time objects are used with the database they have been
	fetched from. So objects that are returned by the methods of a
	:class:`Connection` (or by the methods of other objects) remember this
	connection in the attribute :attr:`connection`, and it will be used when a
	method is called without the argument ``connection`` (or with :const:`None`)::

		for table in db.tables():
			print(table.createsql())

	If no connection is passed and the object has none, methods that access the
	database raise a :exc:`TypeError`.

	The connection is not part of the identity of the object: Objects fetched
	from different databases are equal if they have the same name. This makes
	it possible to compare the content of two databases, e.g.
	``set(db1.tables()) - set(db2.tables())`` are the tables that are missing in
	the second database.
	"""

	def __init__(self, name, connection=None):
		"""
		Create an object from its name ``name``.

		``name`` can be the qualified name in SQL syntax, which will be split
		via :func:`splitname`. So ``Table('my_schema."Order"')`` references the
		table ``Order``, and ``Table("my_schema.Order")`` references the table
		``order``.

		``name`` can also be a tuple (or any other iterable) containing the parts
		of the name as they are stored in the database, i.e. they will be
		neither split nor converted to lowercase. So
		``Table(("my_schema", "Order"))`` references the table ``Order``.
		"""
		if isinstance(name, str):
			name = splitname(name)
		self.names = self.__class__.names(*name)
		self.connection = connection

	@property
	def name(self):
		"""
		The qualified name of the object in SQL syntax.
		"""
		return joinname(self.names)

	def __repr__(self):
		if self.connection is None:
			return f"<{self.__class__.__module__}.{self.__class__.__qualname__} {self.name} at {id(self):#x}>"
		else:
			return f"<{self.__class__.__module__}.{self.__class__.__qualname__} {self.name} dsn={self.connection.dsn!r} at {id(self):#x}>"

	def __eq__(self, other):
		return self.__class__ is other.__class__ and self.names == other.names

	def __ne__(self, other):
		return not self.__eq__(other)

	def __hash__(self):
		return hash(self.__class__.__module__) ^ hash(self.__class__.__qualname__) ^ hash(self.names)

	def getconnection(self, connection):
		if connection is None:
			connection = self.connection
		if connection is None:
			raise TypeError("no connection available")
		return connection

	def getcursor(self, connection):
		return self.getconnection(connection).cursor()

	def references(self, connection=None):
		"""
		Objects directly used by ``self``.

		If ``connection`` is not :const:`None` it will be used as the database
		connection from which to fetch data. If ``connection`` is :const:`None`
		the connection from which ``self`` has been extracted will be used. If
		there is not such connection, you'll get an exception.
		"""
		connection = self.getconnection(connection)
		address = self.address(connection)
		cursor = connection.cursor()
		contypes = list(Constraint.types)
		cursor.execute(t"""
			select distinct
				i.type,
				i.object_names,
				case when p.oid is not null then {_proargtypes:q} end as argtypes,
				t.typtype,
				c.contype
			from
				pg_catalog.pg_depend d
			cross join lateral
				pg_catalog.pg_identify_object_as_address(d.refclassid, d.refobjid, d.refobjsubid) i
			left outer join
				pg_catalog.pg_proc p on d.refclassid = 'pg_proc'::regclass and p.oid = d.refobjid and d.refobjsubid = 0
			left outer join
				pg_catalog.pg_type t on d.refclassid = 'pg_type'::regclass and t.oid = d.refobjid and d.refobjsubid = 0
			left outer join
				pg_catalog.pg_constraint c on d.refclassid = 'pg_constraint'::regclass and c.oid = d.refobjid and d.refobjsubid = 0
			left outer join
				pg_catalog.pg_class r on d.refclassid = 'pg_class'::regclass and r.oid = d.refobjid and d.refobjsubid = 0
			where
				d.classid = {address.classid} and
				d.objid = {address.objid} and
				d.objsubid = {address.objsubid} and
				d.refclassid != 'pg_rewrite'::regclass and
				d.deptype = any('{{n,a}}') and
				(t.typtype is null or t.typtype = 'd') and
				(c.contype is null or c.contype = any({contypes})) and
				(r.relkind is null or r.relkind != 't') and
				(p.prokind is null or p.prokind = any('{{f,p}}'))
		""")
		for r in cursor:
			try:
				yield connection.object_from_identity(*r)
			except SQLTypeUnknownError as exc:
				pass # Ignore unknown types

	def referencesall(self, connection=None, done=None):
		"""
		All objects used by ``self`` (recursively).

		For the meaning of ``connection`` see :meth:`references`.

		``done`` is used internally and shouldn't be passed.
		"""
		if done is None:
			done = set()
		for obj in self.references(connection):
			if obj not in done:
				done.add(obj)
				yield obj
				yield from obj.referencesall(connection, done)

	def referencedby(self, connection=None):
		"""
		Objects using ``self``.

		For the meaning of ``connection`` see :meth:`references`.
		"""
		connection = self.getconnection(connection)
		address = self.address(connection)
		cursor = connection.cursor()
		contypes = list(Constraint.types)
		cursor.execute(t"""
			select distinct
				i.type,
				i.object_names,
				case when p.oid is not null then {_proargtypes:q} end as argtypes,
				t.typtype,
				c.contype
			from
				pg_catalog.pg_depend d
			cross join lateral
				pg_catalog.pg_identify_object_as_address(d.classid, d.objid, d.objsubid) i
			left outer join
				pg_catalog.pg_proc p on d.classid = 'pg_proc'::regclass and p.oid = d.objid and d.objsubid = 0
			left outer join
				pg_catalog.pg_type t on d.classid = 'pg_type'::regclass and t.oid = d.objid and d.objsubid = 0
			left outer join
				pg_catalog.pg_constraint c on d.classid = 'pg_constraint'::regclass and c.oid = d.objid and d.objsubid = 0
			left outer join
				pg_catalog.pg_class r on d.classid = 'pg_class'::regclass and r.oid = d.objid and d.objsubid = 0
			where
				d.refclassid = {address.classid} and
				d.refobjid = {address.objid} and
				d.refobjsubid = {address.objsubid} and
				d.classid != 'pg_rewrite'::regclass and
				d.deptype = any('{{n,a}}') and
				(t.typtype is null or t.typtype = 'd') and
				(c.contype is null or c.contype = any({contypes})) and
				(r.relkind is null or r.relkind != 't') and
				(p.prokind is null or p.prokind = any('{{f,p}}'))
		""")
		for r in cursor:
			try:
				yield connection.object_from_identity(*r)
			except SQLTypeUnknownError as exc:
				pass # Ignore unknown types

	def referencedbyall(self, connection=None, done=None):
		if done is None:
			done = set()
		for obj in self.referencedby(connection):
			if obj not in done:
				done.add(obj)
				yield obj
				yield from obj.referencedbyall(connection, done)


class CommentObject(Object):
	"""
	Base class of all comments.

	A comment has the same name as the object it belongs to (see
	:meth:`object`), so the handling of names is delegated to the class of
	this object.
	"""

	def __init__(self, name, connection=None):
		super().__init__(self.Object(name).names, connection)

	@property
	def name(self):
		return self.object().name

	def address(self, connection=None):
		cursor = self.getcursor(connection)
		self.object()._address(cursor)
		r = cursor.fetchone()
		if r is None:
			raise SQLObjectNotFoundError(self)
		return self.Address(*r)

	def createsql(self, connection=None):
		cursor = self.getcursor(connection)
		self._query(cursor)
		r = cursor.fetchone()
		if r is None:
			raise SQLObjectNotFoundError(self)
		return self._sql(r, r.comment)

	def dropsql(self, connection=None):
		cursor = self.getcursor(connection)
		self._query(cursor)
		r = cursor.fetchone()
		if r is None:
			raise SQLObjectNotFoundError(self)
		return self._sql(r, None)

	def exists(self, connection=None):
		cursor = self.getcursor(connection)
		self._query(cursor)
		r = cursor.fetchone()
		return r is not None

	def _sql(self, record, comment):
		type = self.type.rsplit(None, 1)[0]
		return self._makesql(f"{type} {self.name}", comment)

	def _makesql(self, basesql, comment):
		sql = f"comment on {basesql} is"
		if comment is None:
			sql += " null;"
		elif "\n" in comment:
			sql += f"\n{sqlstr(comment)};"
		else:
			sql += f" {sqlstr(comment)};"
		return sql

	def object(self, connection=None):
		return self.Object(self.names, connection or self.connection)

	def references(self, connection=None):
		yield self.object(connection)


class CommentedObject(Object):
	def comment(self, connection=None):
		return self.Comment(self.names, connection or self.connection)

	def address(self, connection=None):
		cursor = self.getcursor(connection)
		self._address(cursor)
		r = cursor.fetchone()
		if r is None:
			raise SQLObjectNotFoundError(self)
		return self.Address(*r)

	def exists(self, connection=None):
		cursor = self.getcursor(connection)
		self._address(cursor)
		r = cursor.fetchone()
		return r is not None

	def dropsql(self, connection=None, missing_ok=False):
		sql = f"drop {self.type}"
		if missing_ok:
			sql += " if exists"
		sql += f" {self.name};"
		return sql

	def referencedby(self, connection=None):
		connection = self.getconnection(connection)
		yield self.Comment(self.names, connection)
		yield from super().referencedby(connection)


class Schema(CommentedObject):
	type = "schema"
	names = collections.namedtuple("SchemaNames", ["schema"])
	Address = collections.namedtuple("SchemaAddress", ["classid", "objid", "objsubid"], defaults=[0])

	class Comment(CommentObject):
		type = "schema"
		names = collections.namedtuple("SchemaCommentNames", ["schema"])
		Address = collections.namedtuple("SchemaCommentAddress", ["classid", "objid", "objsubid"], defaults=[0])

		def _query(self, cursor):
			query = _schemaquery(t"obj_description(oid, 'pg_namespace') as comment", nsp=self.names.schema)
			query.execute(cursor)

	def _address(self, cursor):
		_schemaquery(t"'pg_namespace'::regclass::int", t"oid", nsp=self.names.schema).execute(cursor)

	def domains(self, connection=None):
		return self.getconnection(connection).domains(schema=self.names.schema)

	def tables(self, connection=None):
		return self.getconnection(connection).tables(schema=self.names.schema)

	def table_columns(self, connection=None):
		return self.getconnection(connection).table_columns(schema=self.names.schema)

	def indexes(self, connection=None):
		return self.getconnection(connection).indexes(schema=self.names.schema)

	def triggers(self, connection=None):
		return self.getconnection(connection).triggers(schema=self.names.schema)

	def pks(self, connection=None):
		return self.getconnection(connection).pks(schema=self.names.schema)

	def fks(self, connection=None):
		return self.getconnection(connection).fks(schema=self.names.schema)

	def unique_constraints(self, connection=None):
		return self.getconnection(connection).unique_constraints(schema=self.names.schema)

	def check_constraints(self, connection=None):
		return self.getconnection(connection).check_constraints(schema=self.names.schema)

	def constraints(self, connection=None):
		return self.getconnection(connection).constraints(schema=self.names.schema)

	def views(self, connection=None):
		return self.getconnection(connection).views(schema=self.names.schema)

	def view_columns(self, connection=None):
		return self.getconnection(connection).view_columns(schema=self.names.schema)

	def mviews(self, connection=None):
		return self.getconnection(connection).mviews(schema=self.names.schema)

	def mview_columns(self, connection=None):
		return self.getconnection(connection).mview_columns(schema=self.names.schema)

	def sequences(self, connection=None):
		return self.getconnection(connection).sequences(schema=self.names.schema)

	def callables(self, connection=None):
		return self.getconnection(connection).callables(schema=self.names.schema)

	def procedures(self, connection=None):
		return self.getconnection(connection).procedures(schema=self.names.schema)

	def functions(self, connection=None):
		return self.getconnection(connection).functions(schema=self.names.schema)

	def createsql(self, connection=None, exists_ok=False):
		if self.names.schema != "public":
			sql = "create schema"
			if exists_ok:
				sql += " if not exists"
			sql += f" {self.name};"
			return sql
		else:
			return None

	def dropsql(self, connection=None, missing_ok=False, cascade=False):
		if self.names.schema != "public":
			sql = "drop schema"
			if missing_ok:
				sql += " if exists"
			sql += f" {self.name}"
			if cascade:
				sql += " cascade"
			sql += ";"
			return sql
		else:
			return None

	def ________________________referencedby(self, connection=None):
		yield from super().referencedby(connection)
		yield from self.domains(connection)
		yield from self.tables(connection)
		yield from self.views(connection)
		yield from self.sequences(connection)
		yield from self.procedures(connection)
		yield from self.functions(connection)


Schema.Comment.Object = Schema


class CommentedSchemaObject(CommentedObject):
	def schema(self, connection=None):
		return Schema((self.names.schema,), connection or self.connection)

	def ______references(self, connection=None):
		yield self.schema(connection)


class Domain(CommentedSchemaObject):
	type = "domain"
	names = collections.namedtuple("DomainNames", ["schema", "domain"])
	Address = collections.namedtuple("DomainAddress", ["classid", "objid", "objsubid"], defaults=[0])

	class Comment(CommentObject):
		type = "domain"
		names = collections.namedtuple("DomainCommentNames", ["schema", "domain"])
		Address = collections.namedtuple("DomainCommentAddress", ["classid", "objid", "objsubid"], defaults=[0])

		def _query(self, cursor):
			query = _domainquery(
				t"obj_description(t.oid, 'pg_type') as comment",
				nsp=self.names.schema,
				domain=self.names.domain
			)
			query.execute(cursor)

	def _address(self, cursor):
		query = _domainquery(
			t"'pg_type'::regclass::int",
			t"t.oid",
			nsp=self.names.schema,
			domain=self.names.domain,
		)
		query.execute(cursor)

	def createsql(self, connection=None):
		cursor = self.getcursor(connection)
		query = _domainquery(
			t"typnotnull",
			t"pg_catalog.format_type(typbasetype, typtypmod) as domain_def",
			nsp=self.names.schema,
			domain=self.names.domain,
		)
		query.execute(cursor)

		r = cursor.fetchone()
		if r is None:
			raise SQLObjectNotFoundError(self)
		notnull = " not null" if r.typnotnull else ""
		return f"create domain {self.name} {r.domain_def}{notnull};"

Domain.Comment.Object = Domain


class ColumnObject(CommentedSchemaObject):
	class Comment(CommentObject):
		def _sql(self, record, comment):
			return self._makesql(f"column {self.name}", comment)

		def _query(self, cursor):
			query = _attquery(
				t"col_description(c.oid, a.attnum) as comment",
				relkind=self.relkind,
				nsp=self.names.schema,
				rel=self.names.relation,
				att=self.names.column,
			)
			query.execute(cursor)

	def _address(self, cursor):
		query = _attquery(
			t"'pg_class'::regclass::int",
			t"c.oid",
			t"a.attnum",
			relkind=self.relkind,
			nsp=self.names.schema,
			rel=self.names.relation,
			att=self.names.column,
		)
		query.execute(cursor)

	def _info(self, connection):
		cursor = self.getcursor(connection)
		cursor.execute(t"""
			select
				a.attnotnull,
				pg_catalog.format_type(a.atttypid, a.atttypmod) as column_type,
				case
					when d.adrelid is not null then pg_catalog.pg_get_expr(d.adbin, d.adrelid)
					else null
				end as default_value
			from
				pg_catalog.pg_namespace n,
				pg_catalog.pg_class c
			join
				pg_catalog.pg_attribute a on c.oid = a.attrelid and a.attnum > 0 and not a.attisdropped
			left outer join
				pg_catalog.pg_attrdef d on d.adrelid = a.attrelid and d.adnum = a.attnum and a.atthasdef
			where
				n.oid = c.relnamespace and
				c.relkind = {self.relkind} and
				n.nspname = {self.names.schema} and
				c.relname = {self.names.relation} and
				a.attname = {self.names.column}
			order by
				attnum
		""")
		return cursor.fetchone()

	def datatype(self, connection=None):
		r = self._info(connection)
		if r is None:
			raise SQLObjectNotFoundError(self)
		return r.column_type

	def default(self, connection=None):
		r = self._info(connection)
		if r is None:
			raise SQLObjectNotFoundError(self)
		return r.default_value

	def nullable(self, connection=None):
		r = self._info(connection)
		if r is None:
			raise SQLObjectNotFoundError(self)
		return not r.attnotnull


class Table(CommentedSchemaObject):
	type = "table"
	names = collections.namedtuple("TableNames", ["schema", "table"])
	Address = collections.namedtuple("TableAddress", ["classid", "objid", "objsubid"], defaults=[0])

	class Comment(CommentObject):
		type = "table comment"
		names = collections.namedtuple("TableCommentNames", ["schema", "table"])
		Address = collections.namedtuple("TableCommentAddress", ["classid", "objid", "objsubid"], defaults=[0])

		def _query(self, cursor):
			query = _relquery(
				t"obj_description(r.oid, 'pg_class') as comment",
				relkind="r",
				nsp=self.names.schema,
				rel=self.names.table,
			)
			query.execute(cursor)

	class Column(ColumnObject):
		type = "table column"
		names = collections.namedtuple("TableColumnNames", ["schema", "relation", "column"])
		Address = collections.namedtuple("TableColumnAddress", ["classid", "objid", "objsubid"], defaults=[0])
		relkind = "r"

		class Comment(ColumnObject.Comment):
			type = "table column comment"
			names = collections.namedtuple("TableColumnCommentNames", ["schema", "relation", "column"])
			Address = collections.namedtuple("TableColumnCommentAddress", ["classid", "objid", "objsubid"], defaults=[0])
			relkind = "r"

		def table(self, connection=None):
			return Table((self.names.schema, self.names.relation), connection or self.connection)

		def ____________references(self, connection=None):
			yield self.table(connection)

		def addsql(self, connection=None, exists_ok=False):
			r = self._info(connection)
			sql = f"alter table {joinname((self.names.schema, self.names.relation))} add column"
			if exists_ok:
				sql += " if not exists"
			sql += f" {quote(self.names.column)} {r.column_type}"
			if r.attnotnull:
				sql += " not null"
			sql += ";"
			return sql

		def dropsql(self, connection=None, missing_ok=False, cascade=False):
			sql = f"alter table {joinname((self.names.schema, self.names.relation))} drop column"
			if missing_ok:
				sql += " if exists"
			sql += f" {quote(self.names.column)}"
			if cascade:
				sql += " cascade"
			sql += ";"
			return sql

	def _address(self, cursor):
		query = _relquery(
			t"'pg_class'::regclass::int",
			t"r.oid",
			relkind="r",
			nsp=self.names.schema,
			rel=self.names.table,
		)
		query.execute(cursor)

	def columns(self, connection=None):
		connection = self.getconnection(connection)
		return connection.table_columns(schema=self.names.schema, tablename=self.names.table)

	def indexes(self, connection=None):
		connection = self.getconnection(connection)
		return connection.indexes(schema=self.names.schema, tablename=self.names.table)

	def triggers(self, connection=None):
		connection = self.getconnection(connection)
		return connection.triggers(schema=self.names.schema, tablename=self.names.table)

	def pk(self, connection=None):
		cursor = self.getcursor(connection)
		oid = self.address(cursor.connection).objid
		cursor.execute(t"""
			select
				c.conname
			from
				pg_catalog.pg_constraint c
			where
				conrelid = {oid} and
				contype = 'p'
		""")
		r = cursor.fetchone()
		if r is None:
			return None
		else:
			return PrimaryKey((*self.names, r.conname), cursor.connection)

	def fks(self, connection=None):
		connection = self.getconnection(connection)
		return connection.fks(schema=self.names.schema, tablename=self.names.table)

	def unique_constraints(self, connection=None):
		connection = self.getconnection(connection)
		return connection.unique_constraints(schema=self.names.schema, tablename=self.names.table)

	def check_constraints(self, connection=None):
		connection = self.getconnection(connection)
		return connection.check_constraints(schema=self.names.schema, tablename=self.names.table)

	def constraints(self, connection=None):
		connection = self.getconnection(connection)
		return connection.constraints(schema=self.names.schema, tablename=self.names.table)

	def records(self, connection=None):
		cursor = self.getcursor(connection)
		cursor.execute(t"select * from {self.names.schema:i}.{self.names.table:i}")
		yield from cursor

	def createsql(self, connection=None):
		cursor = self.getcursor(connection)

		oid = self.address(cursor.connection).objid
		query = (_SQL()
			.select(t"a.attname")
			.select(t"a.attnum")
			.select(t"a.attnotnull")
			.select(t"pg_catalog.format_type(a.atttypid, a.atttypmod) as column_type")
			.select(t"""
				case
					when d.adrelid is not null then pg_catalog.pg_get_expr(d.adbin, d.adrelid)
					else null
				end as default_value
			""")
			.from_(t"pg_catalog.pg_class c")
			.join(t"pg_catalog.pg_attribute a on c.oid = a.attrelid and a.attnum > 0 and not a.attisdropped")
			.left_outer_join(t"pg_catalog.pg_attrdef d on d.adrelid = a.attrelid and d.adnum = a.attnum and a.atthasdef")
			.order_by(t"attnum")
			.where(t"c.oid = {oid}")
		)

		query.execute(cursor)

		sql = f"create table {self.name}\n"
		sql += f"(\n"
		for (last, column) in misc.islast(cursor):
			column_term = "" if last else ","
			notnull = " not null" if column.attnotnull else ""
			default = f" default {column.default_value}" if column.default_value is not None else ""
			sql += f"\t{quote(column.attname)} {column.column_type}{default}{notnull}{column_term}\n"
		sql += f");"
		return sql

	def mview(self, connection=None):
		raise NotImplementedError

	def ismview(self, connection=None):
		raise NotImplementedError

	def _____referencedby(self, connection=None):
		yield from super().referencedby(connection)
		yield from self.indexes(connection)
		yield from self.triggers(connection)
		pk = self.pk(connection)
		if pk is not None:
			yield pk
		yield from self.fks(connection)
		yield from self.unique_constraints(connection)
		yield from self.check_constraints(connection)

Table.Comment.Object = Table
Table.Column.Comment.Object = Table.Column


class Index(CommentedSchemaObject):
	type = "index"
	names = collections.namedtuple("IndexNames", ["schema", "index"])
	Address = collections.namedtuple("IndexAddress", ["classid", "objid", "objsubid"], defaults=[0])

	class Comment(CommentObject):
		type = "index comment"
		names = collections.namedtuple("IndexCommentNames", ["schema", "index"])
		Address = collections.namedtuple("IndexCommentAddress", ["classid", "objid", "objsubid"], defaults=[0])

		def _query(self, cursor):
			query = _indquery(
				t"obj_description(c.oid, 'pg_class') as comment",
				nsp=self.names.schema,
				ind=self.names.index,
			)
			query.execute(cursor)

	def _address(self, cursor):
		query = _indquery(
			t"'pg_class'::regclass::int",
			t"c.oid",
			nsp=self.names.schema,
			ind=self.names.index,
		)
		query.execute(cursor)

	def createsql(self, connection=None, exists_ok=False):
		cursor = self.getcursor(connection)
		query = (_SQL()
			.select(t"pg_catalog.pg_get_indexdef(i.indexrelid) as index_def")
			.from_(t"pg_catalog.pg_namespace n")
			.join(t"pg_catalog.pg_class c on n.oid = c.relnamespace")
			.join(t"pg_catalog.pg_index i on c.oid = i.indexrelid")
			.where(t"n.nspname = {self.names.schema}")
			.where(t"c.relname = {self.names.index}")
			.where(t"not i.indisprimary")
		)
		sql = query.execute(cursor).fetchone().index_def
		(prefix, sql) = sql.split(None, 1)
		if prefix.lower() != "create":
			raise ValueError(f"Can't parse index {self.name}")
		(prefix, sql) = sql.split(None, 1)
		if prefix.lower() == "unique":
			(prefix, sql) = sql.split(None, 1)
			unique = " unique"
		else:
			unique = ""
		if prefix.lower() != "index":
			raise ValueError(f"Can't parse index {self.name}")
		exists_ok = " if not exists" if exists_ok else ""
		return f"create{unique} index{exists_ok} {sql};"

	def dropsql(self, connection=None, missing_ok=False, cascade=False):
		sql = "drop index"
		if missing_ok:
			sql += " if exists"
		sql += f" {self.name}"
		if cascade:
			sql += " cascade"
		sql += ";"
		return sql

	def rebuildsql(self, connection=None):
		raise NotImplementedError

	def constraint(self, connection=None):
		raise NotImplementedError

	def isconstraint(self, connection=None):
		raise NotImplementedError

	def table(self, connection=None):
		raise NotImplementedError

	def columns(self, connection=None):
		raise NotImplementedError

Index.Comment.Object = Index


class Trigger(CommentedSchemaObject):
	type = "trigger"
	names = collections.namedtuple("TriggerNames", ["schema", "table", "trigger"])
	Address = collections.namedtuple("TriggerAddress", ["classid", "objid", "objsubid"], defaults=[0])

	class Comment(CommentObject):
		type = "trigger comment"
		names = collections.namedtuple("TriggerCommentNames", ["schema", "table", "trigger"])
		Address = collections.namedtuple("TriggerCommentAddress", ["classid", "objid", "objsubid"], defaults=[0])

		def _sql(self, record, comment):
			return self._makesql(f"trigger {quote(self.names.trigger)} on {joinname((self.names.schema, self.names.table))}", comment)

		def _query(self, cursor):
			query = _tgquery(
				t"obj_description(t.oid) as comment",
				nsp=self.names.schema,
				rel=self.names.table,
				tg=self.names.trigger,
			)
			query.execute(cursor)

	def _address(self, cursor):
		query = _tgquery(
			t"'pg_trigger'::regclass::int",
			t"t.oid",
			nsp=self.names.schema,
			rel=self.names.table,
			tg=self.names.trigger,
		)
		query.execute(cursor)

	def createsql(self, connection=None):
		cursor = self.getcursor(connection)
		cursor.execute(t"""
			select
				pg_get_triggerdef(t.oid, true) as trigger_def
			from
				pg_catalog.pg_namespace n,
				pg_catalog.pg_class c,
				pg_catalog.pg_trigger t
			where
				n.oid = c.relnamespace and
				c.oid = t.tgrelid and
				n.nspname = {self.names.schema} and
				c.relname = {self.names.table} and
				t.tgname = {self.names.trigger} and
				not t.tgisinternal
		""")

		r = cursor.fetchone()
		if r is None:
			raise SQLObjectNotFoundError(self)
		return f"{r.trigger_def};"

	def dropsql(self, connection=None, missing_ok=False, cascade=False):
		sql = "drop trigger"
		if missing_ok:
			sql += " if exists"
		sql += f" {quote(self.names.trigger)} on {joinname((self.names.schema, self.names.table))}"
		if cascade:
			sql += " cascade"
		sql += ";"
		return sql

	def table(self, connection=None):
		return Table((self.names.schema, self.names.table), connection or self.connection)

	def ____________references(self, connection=None):
		yield self.table(connection)

Trigger.Comment.Object = Trigger


class Constraint(CommentedSchemaObject):
	"""
	Base class of all table constraints.

	The name of a constraint always consists of three parts:
	``schema.table.constraint``, since Postgres only requires constraint names
	to be unique within their table. This is true for all types of constraints,
	although the name of a primary key or unique constraint is in fact unique
	within its schema (since the index implementing the constraint has the same
	name and index names must be unique within the schema).

	Not null constraints are not treated as objects (although Postgres stores
	them as constraints): They are created by the ``create table`` statement of
	their table (see :meth:`Table.createsql`) and are dropped together with it.
	So neither :meth:`Connection.constraints` nor :meth:`Object.references`
	and :meth:`Object.referencedby` will return them.
	"""

	class Comment(CommentObject):
		def _query(self, cursor):
			cursor.execute(t"""
			select
				obj_description(c.oid) as comment
			from
				pg_catalog.pg_namespace n,
				pg_catalog.pg_constraint c,
				pg_catalog.pg_class r
			where
				n.oid = c.connamespace and
				c.conrelid = r.oid and
				n.nspname = {self.names.schema} and
				r.relname = {self.names.table} and
				c.conname = {self.names.constraint} and
				c.contype = {self.contype}
			""")

		def _sql(self, record, comment):
			return self._makesql(f"constraint {quote(self.names.constraint)} on {joinname((self.names.schema, self.names.table))}", comment)

	def _address(self, cursor):
		query = _conquery(
			t"'pg_constraint'::regclass::int",
			t"c.oid",
			contype=self.contype,
			nsp=self.names.schema,
			rel=self.names.table,
			con=self.names.constraint,
		)
		query.execute(cursor)

	def createsql(self, connection=None):
		cursor = self.getcursor(connection)
		cursor.execute(t"""
			select
				pg_catalog.pg_get_constraintdef(c.oid, true) as constraint_def
			from
				pg_catalog.pg_namespace n,
				pg_catalog.pg_constraint c,
				pg_catalog.pg_class r
			where
				n.oid = c.connamespace and
				c.conrelid = r.oid and
				n.nspname = {self.names.schema} and
				r.relname = {self.names.table} and
				c.conname = {self.names.constraint} and
				c.contype = {self.contype}
		""")
		r = cursor.fetchone()
		if r is None:
			raise SQLObjectNotFoundError(self)
		return f"alter table {joinname((self.names.schema, self.names.table))} add constraint {quote(self.names.constraint)} {r.constraint_def};"

	def dropsql(self, connection=None, missing_ok=False):
		sql = f"alter table {joinname((self.names.schema, self.names.table))} drop constraint"
		if missing_ok:
			sql += " if exists"
		sql += f" {quote(self.names.constraint)};"
		return sql

	def enablesql(self, connection=None):
		cursor = self.getcursor(connection)
		raise NotImplementedError

	def disablesql(self, connection=None):
		cursor = self.getcursor(connection)
		raise NotImplementedError

	def isenabled(self, connection=None):
		cursor = self.getcursor(connection)
		raise NotImplementedError

	def table(self, connection=None):
		return Table((self.names.schema, self.names.table), connection or self.connection)

	def _________________references(self, connection=None):
		yield self.table(connection)


class PrimaryKey(Constraint):
	type = "primary key"
	names = collections.namedtuple("PrimaryKeyNames", ["schema", "table", "constraint"])
	Address = collections.namedtuple("PrimaryKeyAddress", ["classid", "objid", "objsubid"], defaults=[0])
	contype = "p"

	class Comment(Constraint.Comment):
		type = "primary key comment"
		names = collections.namedtuple("PrimaryKeyCommentNames", ["schema", "table", "constraint"])
		Address = collections.namedtuple("PrimaryKeyCommentAddress", ["classid", "objid", "objsubid"], defaults=[0])
		contype = "p"

	def columns(self, connection=None):
		raise NotImplementedError

PrimaryKey.Comment.Object = PrimaryKey


class ForeignKey(Constraint):
	type = "foreign key"
	names = collections.namedtuple("ForeignKeyNames", ["schema", "table", "constraint"])
	Address = collections.namedtuple("ForeignKeyAddress", ["classid", "objid", "objsubid"], defaults=[0])
	contype = "f"

	class Comment(Constraint.Comment):
		type = "foreign key comment"
		names = collections.namedtuple("ForeignKeyCommentNames", ["schema", "table", "constraint"])
		Address = collections.namedtuple("ForeignKeyCommentAddress", ["classid", "objid", "objsubid"], defaults=[0])
		contype = "f"

	def columns(self, connection=None):
		raise NotImplementedError

	def refconstraint(self, connection=None):
		raise NotImplementedError

ForeignKey.Comment.Object = ForeignKey


class UniqueConstraint(Constraint):
	type = "unique constraint"
	names = collections.namedtuple("UniqueConstraintNames", ["schema", "table", "constraint"])
	Address = collections.namedtuple("UniqueConstraintAddress", ["classid", "objid", "objsubid"], defaults=[0])
	contype = "u"

	class Comment(Constraint.Comment):
		type = "unique constraint comment"
		names = collections.namedtuple("UniqueConstraintCommentNames", ["schema", "table", "constraint"])
		Address = collections.namedtuple("UniqueConstraintCommentAddress", ["classid", "objid", "objsubid"], defaults=[0])
		contype = "u"

	def columns(self, connection=None):
		raise NotImplementedError

UniqueConstraint.Comment.Object = UniqueConstraint


class CheckConstraint(Constraint):
	type = "check constraint"
	names = collections.namedtuple("CheckConstraintNames", ["schema", "table", "constraint"])
	Address = collections.namedtuple("CheckConstraintAddress", ["classid", "objid", "objsubid"], defaults=[0])
	contype = "c"

	class Comment(Constraint.Comment):
		type = "check constraint comment"
		names = collections.namedtuple("CheckConstraintCommentNames", ["schema", "table", "constraint"])
		Address = collections.namedtuple("CheckConstraintCommentAddress", ["classid", "objid", "objsubid"], defaults=[0])
		contype = "c"

CheckConstraint.Comment.Object = CheckConstraint


Constraint.types = dict(
	p=PrimaryKey,
	f=ForeignKey,
	u=UniqueConstraint,
	c=CheckConstraint,
)


class View(CommentedSchemaObject):
	type = "view"
	relkind = "v"
	names = collections.namedtuple("ViewNames", ["schema", "view"])
	Address = collections.namedtuple("ViewAddress", ["classid", "objid", "objsubid"], defaults=[0])

	class Comment(CommentObject):
		type = "view comment"
		relkind = "v"
		names = collections.namedtuple("ViewCommentNames", ["schema", "view"])
		Address = collections.namedtuple("ViewCommentAddress", ["classid", "objid", "objsubid"], defaults=[0])

		def _query(self, cursor):
			query = _relquery(
				t"obj_description(r.oid, 'pg_class') as comment",
				relkind=self.relkind,
				nsp=self.names.schema,
				rel=self.names.view,
			)
			query.execute(cursor)

	class Column(ColumnObject):
		type = "view column"
		names = collections.namedtuple("ViewColumnNames", ["schema", "relation", "column"])
		Address = collections.namedtuple("ViewColumnAddress", ["classid", "objid", "objsubid"], defaults=[0])
		relkind = "v"

		class Comment(ColumnObject.Comment):
			type = "view column comment"
			names = collections.namedtuple("ViewColumnCommentNames", ["schema", "relation", "column"])
			Address = collections.namedtuple("ViewColumnCommentAddress", ["classid", "objid", "objsubid"], defaults=[0])
			relkind = "v"

		def view(self, connection=None):
			return View((self.names.schema, self.names.relation), connection or self.connection)

		def ________________references(self, connection=None):
			yield self.view(connection)

	def _address(self, cursor):
		query = _relquery(
			t"'pg_class'::regclass::int",
			t"r.oid",
			relkind=self.relkind,
			nsp=self.names.schema,
			rel=self.names.view,
		)
		query.execute(cursor)

	def columns(self, connection=None):
		connection = self.getconnection(connection)
		return connection.view_columns(schema=self.names.schema, viewname=self.names.view)

	def records(self, connection=None):
		cursor = self.getcursor(connection)
		cursor.execute(t"select * from {self.names.schema:i}.{self.names.view:i}")
		yield from cursor

	def _definition(self, connection):
		cursor = self.getcursor(connection)
		query = _relquery(
			t"pg_catalog.pg_get_viewdef(r.oid) as view_def",
			t"r.relispopulated",
			relkind=self.relkind,
			nsp=self.names.schema,
			rel=self.names.view,
		)
		query.execute(cursor)
		r = cursor.fetchone()
		if r is None:
			raise SQLObjectNotFoundError(self)
		# The definition returned by Postgres already ends with a semicolon
		return (r.view_def.rstrip().removesuffix(";"), r.relispopulated)

	def createsql(self, connection=None):
		(view_def, populated) = self._definition(connection)
		return f"create or replace view {self.name}\nas\n{view_def};"

View.Comment.Object = View
View.Column.Comment.Object = View.Column


class MaterializedView(View):
	type = "materialized view"
	relkind = "m"
	names = collections.namedtuple("MaterializedViewNames", ["schema", "view"])
	Address = collections.namedtuple("MaterializedViewAddress", ["classid", "objid", "objsubid"], defaults=[0])

	class Comment(View.Comment):
		type = "materialized view comment"
		relkind = "m"
		names = collections.namedtuple("MaterializedViewCommentNames", ["schema", "view"])
		Address = collections.namedtuple("MaterializedViewCommentAddress", ["classid", "objid", "objsubid"], defaults=[0])

	class Column(View.Column):
		type = "materialized view column"
		names = collections.namedtuple("MaterializedViewColumnNames", ["schema", "relation", "column"])
		Address = collections.namedtuple("MaterializedViewColumnAddress", ["classid", "objid", "objsubid"], defaults=[0])
		relkind = "m"

		class Comment(View.Column.Comment):
			type = "materialized view column comment"
			names = collections.namedtuple("MaterializedViewColumnCommentNames", ["schema", "relation", "column"])
			Address = collections.namedtuple("MaterializedViewColumnCommentAddress", ["classid", "objid", "objsubid"], defaults=[0])
			relkind = "m"

		def view(self, connection=None):
			return MaterializedView((self.names.schema, self.names.relation), connection or self.connection)

	def columns(self, connection=None):
		connection = self.getconnection(connection)
		return connection.mview_columns(schema=self.names.schema, viewname=self.names.view)

	def createsql(self, connection=None):
		(view_def, populated) = self._definition(connection)
		sql = f"create materialized view {self.name}\nas\n{view_def}"
		if not populated:
			sql += "\nwith no data"
		sql += ";"
		return sql

MaterializedView.Comment.Object = MaterializedView
MaterializedView.Column.Comment.Object = MaterializedView.Column


class Sequence(CommentedSchemaObject):
	type = "sequence"
	names = collections.namedtuple("SequenceNames", ["schema", "sequence"])
	Address = collections.namedtuple("SequenceAddress", ["classid", "objid", "objsubid"], defaults=[0])

	seqtypes = dict(
		int2=(-(1<<15), (1<<15)-1, "smallint"),
		int4=(-(1<<31), (1<<31)-1, "integer"),
		int8=(-(1<<63), (1<<63)-1, "bigint"),
	)

	class Comment(CommentObject):
		type = "sequence comment"
		names = collections.namedtuple("SequenceCommentNames", ["schema", "sequence"])
		Address = collections.namedtuple("SequenceCommentAddress", ["classid", "objid", "objsubid"], defaults=[0])

		def _query(self, cursor):
			query = _relquery(
				t"obj_description(r.oid, 'pg_class') as comment",
				relkind="S",
				nsp=self.names.schema,
				rel=self.names.sequence,
			)
			query.execute(cursor)

	def _address(self, cursor):
		query = (_SQL()
			.select(t"'pg_class'::regclass::int")
			.select(t"t.oid")
			.from_(t"pg_catalog.pg_namespace n")
			.join(t"pg_catalog.pg_class c on n.oid = c.relnamespace")
			.join(t"pg_catalog.pg_sequence s on c.oid = s.seqrelid")
			.join(t"pg_catalog.pg_type t on c.oid = s.seqrelid and s.seqtypid = t.oid")
			.where(t"c.relkind = 'S'")
			.where(t"n.nspname = {self.names.schema}")
			.where(t"c.relname = {self.names.sequence}")
		)
		query.execute(cursor)

	def createsql(self, connection=None, exists_ok=False):
		cursor = self.getcursor(connection)
		query = (_SQL()
			.select(t"s.*")
			.select(t"t.typname")
			.from_(t"pg_catalog.pg_namespace n")
			.join(t"pg_catalog.pg_class c on n.oid = c.relnamespace")
			.join(t"pg_catalog.pg_sequence s on c.oid = s.seqrelid")
			.join(t"pg_catalog.pg_type t on c.oid = s.seqrelid and s.seqtypid = t.oid")
			.where(t"c.relkind = 'S'")
			.where(t"n.nspname = {self.names.schema}")
			.where(t"c.relname = {self.names.sequence}")
		)
		r = query.execute(cursor).fetchone()
		if r is None:
			raise SQLObjectNotFoundError(self)
		sql = f"create sequence"
		if exists_ok:
			sql += " if not exists"
		sql += f" {self.name}"
		# Postgres only supports ``smallint``, ``integer`` and ``bigint`` for sequences
		type = self.seqtypes[r.typname]
		if r.typname != "int8":
			sql += f" as {type[2]}"
		if r.seqincrement != 1:
			sql += f" increment by {r.seqincrement}"
		minvalue = 1 if r.seqincrement > 0 else type[0]
		if r.seqmin is None:
			sql += f" no minvalue"
		elif r.seqmin != minvalue:
			sql += f" minvalue {r.seqmin}"
		maxvalue = (type[1] if r.seqincrement > 0 else -1)
		if r.seqmax is None:
			sql += f" no maxvalue"
		elif r.seqmax != maxvalue:
			sql += f" maxvalue {r.seqmax}"
		if r.seqmin is not None:
			minvalue = r.seqmin
		if r.seqmax is not None:
			maxvalue = r.seqmax
		if r.seqstart != (minvalue if r.seqincrement > 0 else maxvalue):
			sql += f" start with {r.seqstart}"
		if r.seqcache != 1:
			sql += f" cache {r.seqcache}"
		if r.seqcycle:
			sql += f" cycle"
		sql += ";"
		return sql

Sequence.Comment.Object = Sequence


class CallableObject(CommentedSchemaObject):
	"""
	Base class of :class:`Procedure` and :class:`Function`.

	As Postgres supports overloading, a routine is not identified by its
	schema and name alone, but also by the types of its input arguments (i.e.
	the arguments with the mode ``in``, ``inout`` or ``variadic``). So
	:attr:`names` has a third part ``argtypes``, which is a tuple of type names
	in SQL syntax::

		postsql.Function(("my_schema", "f", ("integer", "text")))

	In :attr:`name` these types are appended as an argument list
	(``my_schema.f(integer, text)``) and the name can be passed to the
	constructor in this form too.

	``argtypes`` can also be :const:`None` (or missing), which means that the
	argument types are unspecified (the :attr:`name` of this object is
	``my_schema.f``). Such an object references the only routine with this
	name. If there's more than one, methods that access the database will raise
	an :exc:`SQLObjectAmbiguousError` (this is what Postgres itself does for
	e.g. ``drop function my_schema.f``). Note that this is different from an
	empty tuple (``my_schema.f()``), which references the routine without
	arguments.

	For objects returned by the methods of a :class:`Connection` (or by other
	objects) ``argtypes`` always contains the types the way Postgres spells
	them (e.g. ``integer`` or ``character varying``), and types that are not
	builtin are always qualified with their schema
	(e.g. ``my_schema."Id"``). When an object is created from a name, the types
	are used as given (in a string only whitespace is normalized and unquoted
	letters are converted to lowercase). This means that ``Function("s.f(int4)")``
	and ``Function("s.f(integer)")`` are different objects, although both
	reference the same function in the database. :meth:`resolve` returns the
	object with the types as Postgres spells them.
	"""

	class Comment(CommentObject):
		def _query(self, cursor):
			self.object()._query(cursor, t"obj_description(p.oid, 'pg_proc') as comment")

	def __init__(self, name, connection=None):
		if isinstance(name, str):
			name = _splitcallablename(name)
		super().__init__(name, connection)
		argtypes = self.names.argtypes
		if argtypes is not None:
			if isinstance(argtypes, str):
				raise TypeError(f"argument types must be a tuple of type names, not {argtypes!r}")
			self.names = self.names._replace(argtypes=tuple(argtypes))

	@property
	def name(self):
		name = joinname((self.names.schema, self.names.callable))
		if self.names.argtypes is not None:
			name += f"({', '.join(self.names.argtypes)})"
		return name

	def _query(self, cursor, *fields, lan=False):
		"""
		Execute a query that returns ``fields`` for the routine ``self``.

		If the argument types of ``self`` are unspecified and there are several
		routines with this name, an :exc:`SQLObjectAmbiguousError` is raised.
		"""
		query = _proquery(
			*fields,
			prokind=self.prokind,
			nsp=self.names.schema,
			pro=self.names.callable,
			lan=lan,
		)
		if self.names.argtypes is not None:
			query.where(t"p.oid = pg_catalog.to_regprocedure({self.name})")
		query.execute(cursor)
		if cursor.rowcount > 1:
			raise SQLObjectAmbiguousError(self)
		return cursor

	def resolve(self, connection=None):
		"""
		Return ``self`` with the argument types as Postgres spells them.

		For example ``Function("s.f(int4)").resolve()`` returns
		``Function("s.f(integer)")``. If the argument types of ``self`` are
		unspecified, the result has the argument types of the routine that
		``self`` references.
		"""
		connection = self.getconnection(connection)
		r = self._query(connection.cursor(), t"{_proargtypes:q} as argtypes").fetchone()
		if r is None:
			raise SQLObjectNotFoundError(self)
		return self.__class__((self.names.schema, self.names.callable, r.argtypes), connection)

	def arguments(self, connection=None):
		raise NotImplementedError

	def __call__(self, cursor, *args, **kwargs):
		raise NotImplementedError

	def _address(self, cursor):
		self._query(cursor, t"'pg_proc'::regclass::int", t"p.oid")

	def createsql(self, connection=None):
		cursor = self.getcursor(connection)
		r = self._query(
			cursor,
			t"p.prokind",
			t"p.proname",
			t"l.lanname",
			t"p.provolatile",
			t"p.prosrc",
			t"pg_catalog.pg_get_function_arguments(p.oid) as args_def",
			t"pg_catalog.pg_get_function_result(p.oid) as return_def",
			lan=True,
		).fetchone()
		if r is None:
			raise SQLObjectNotFoundError(self)

		name = joinname((self.names.schema, self.names.callable))
		sql = f"create or replace {self.type} {name}({r.args_def})\n"
		if len(sql) > 80 or r.args_def:
			args = split_comma(r.args_def)
			sql = f"create or replace {self.type} {name}(\n"
			for (last, arg) in misc.islast(args):
				comma = "" if last else ","
				sql += f"\t{arg}{comma}\n"
			sql += ")\n"
		if r.return_def is not None:
			sql += f"returns {r.return_def}\n"
		sql += f"language {quote(r.lanname)}\n"
		if r.provolatile == "i":
			sql += f"immutable\n"
		elif r.provolatile == "s":
			sql += f"stable\n"
		sql += f"as ${self.type}$\n"
		sql += f"{r.prosrc.strip()}\n"
		sql += f"${self.type}$\n"
		sql += ";"
		return sql


class Procedure(CallableObject):
	type = "procedure"
	names = collections.namedtuple("ProcedureNames", ["schema", "callable", "argtypes"], defaults=[None])
	Address = collections.namedtuple("ProcedureAddress", ["classid", "objid", "objsubid"], defaults=[0])
	prokind = "p"

	class Comment(CallableObject.Comment):
		type = "procedure comment"
		names = collections.namedtuple("ProcedureCommentNames", ["schema", "callable", "argtypes"], defaults=[None])
		Address = collections.namedtuple("ProcedureCommentAddress", ["classid", "objid", "objsubid"], defaults=[0])
		prokind = "p"

Procedure.Comment.Object = Procedure


class Function(CallableObject):
	type = "function"
	names = collections.namedtuple("FunctionNames", ["schema", "callable", "argtypes"], defaults=[None])
	Address = collections.namedtuple("FunctionAddress", ["classid", "objid", "objsubid"], defaults=[0])
	prokind = "f"

	class Comment(CallableObject.Comment):
		type = "function comment"
		names = collections.namedtuple("FunctionCommentNames", ["schema", "callable", "argtypes"], defaults=[None])
		Address = collections.namedtuple("FunctionCommentAddress", ["classid", "objid", "objsubid"], defaults=[0])
		prokind = "f"

Function.Comment.Object = Function


CallableObject.types = dict(
	f=Function,
	p=Procedure,
)


# Maps the object types returned by ``pg_identify_object_as_address()`` to our
# classes (constraints and types are handled by ``object_from_identity()``)
_identitytypes = {
	"schema": Schema,
	"table": Table,
	"table column": Table.Column,
	"view": View,
	"view column": View.Column,
	"materialized view": MaterializedView,
	"materialized view column": MaterializedView.Column,
	"trigger": Trigger,
	"index": Index,
	"sequence": Sequence,
	"function": Function,
	"procedure": Procedure,
}
