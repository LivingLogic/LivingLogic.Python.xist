#! /usr/bin/env/python
# -*- coding: utf-8 -*-
# cython: language_level=3, always_allow_keywords=True

## Copyright 2022-2022 by LivingLogic AG, Bayreuth/Germany
## Copyright 2022-2022 by Walter Dörwald
##
## All Rights Reserved
##
## See ll/xist/__init__.py for the license


import os

import pytest

from ll import postsql


dbname = os.environ.get("LL_POSTSQL_TEST_CONNECT") # Need a connectstring as environment var


###
### Test objects
###
### The tests don't require any existing content in the test database, and
### they don't leave anything behind: All objects that are needed are created
### in the schema ``schemaname`` in a transaction that is rolled back after
### the tests have run. As other content of the database is unknown, all
### tests only look at objects in this schema.
###
### The schema and some of the objects have names that must be quoted. When
### the tests run in parallel (via ``pytest-xdist``) each worker uses its own
### schema, so that the workers don't have to wait for each other.
###

schemaname = "LL.PostSQL Test"
if "PYTEST_XDIST_WORKER" in os.environ:
	schemaname += f" {os.environ['PYTEST_XDIST_WORKER']}"

s = postsql.quote(schemaname)

setup = [
	f"""drop schema if exists {s} cascade""",
	f"""create schema {s}""",
	f"""comment on schema {s} is 'The test schema'""",
	f"""create domain {s}.amount as numeric(10, 2)""",
	f"""create domain {s}."Id" as integer""",
	f"""comment on domain {s}."Id" is 'An identifier'""",
	f"""create sequence {s}.person_seq""",
	f"""create sequence {s}."Order Seq" as smallint increment by 10 minvalue 100 maxvalue 1000 start with 200 cache 5 cycle""",
	f"""comment on sequence {s}."Order Seq" is 'Identifiers for orders'""",
	f"""
		create table {s}.person
		(
			id {s}."Id" not null default nextval('{s}.person_seq'),
			firstname varchar(100) not null,
			lastname text,
			email text,
			age integer default 42,
			created timestamp without time zone default now(),
			constraint person_pk primary key (id),
			constraint person_email_uq unique (email),
			constraint person_age_ck check (age >= 0)
		)
	""",
	f"""comment on table {s}.person is 'A person'""",
	f"""comment on column {s}.person.firstname is 'The first name'""",
	f"""comment on constraint person_pk on {s}.person is 'The primary key'""",
	f"""comment on constraint person_age_ck on {s}.person is 'No negative age'""",
	f"""
		create table {s}."Order"
		(
			"Id" integer not null,
			"Person Id" {s}."Id" not null,
			amount {s}.amount,
			"select" text,
			constraint "Order PK" primary key ("Id"),
			constraint "Order Person FK" foreign key ("Person Id") references {s}.person(id),
			constraint "Order Select UQ" unique ("select"),
			constraint "Order Amount CK" check (amount > 0)
		)
	""",
	f"""comment on table {s}."Order" is 'An order
of a person'""",
	f"""comment on column {s}."Order"."Person Id" is 'Who''s order is this?'""",
	f"""comment on constraint "Order Person FK" on {s}."Order" is 'The person'""",
	f"""create index person_lastname_ix on {s}.person(lastname)""",
	f"""create unique index "Order Ix" on {s}."Order"("Person Id", amount)""",
	f"""comment on index {s}."Order Ix" is 'An index'""",
	f"""insert into {s}.person (firstname, lastname, email) values ('Max', 'Mustermann', 'max@example.org')""",
	f"""insert into {s}.person (firstname, lastname, email) values ('Erika', 'Mustermann', 'erika@example.org')""",
	f"""create function {s}.f() returns integer language sql as $$ select 0 $$""",
	f"""create function {s}.f(integer) returns integer language sql immutable as $$ select 1 $$""",
	f"""create function {s}.f(a text, b {s}."Id") returns integer language sql stable as $$ select 2 $$""",
	f"""create function {s}."F"(a integer, b character varying, c {s}."Id"[], out d integer, variadic e numeric[]) language plpgsql as $$ begin d := 3; end $$""",
	f"""create function {s}.single(a timestamp with time zone) returns setof integer language sql as $$ select 4 $$""",
	f"""create function {s}.person_change() returns trigger language plpgsql as $$ begin return new; end $$""",
	f"""comment on function {s}.f() is 'No arguments'""",
	f"""comment on function {s}.f(integer) is 'One argument'""",
	f"""comment on function {s}.single is 'Not overloaded'""",
	f"""create procedure {s}.p() language plpgsql as $$ begin null; end $$""",
	f"""create procedure {s}.p(in a integer, out b text, inout c "char") language plpgsql as $$ begin b := 'x'; end $$""",
	f"""comment on procedure {s}.p() is 'No arguments'""",
	f"""create view {s}.person_view as select id, firstname || ' ' || lastname as name, {s}.f(age) as f from {s}.person""",
	f"""comment on view {s}.person_view is 'A view'""",
	f"""comment on column {s}.person_view.name is 'The full name'""",
	f"""create view {s}."Order View" as select "Id", "select" from {s}."Order" """,
	f"""create materialized view {s}.person_mview as select id, lastname from {s}.person""",
	f"""comment on materialized view {s}.person_mview is 'A materialized view'""",
	f"""comment on column {s}.person_mview.lastname is 'The last name'""",
	f"""create materialized view {s}."Order MView" as select "Id", amount from {s}."Order" with no data""",
	f"""create trigger person_tg before insert or update on {s}.person for each row execute function {s}.person_change()""",
	f"""create trigger "Order Trigger" after delete on {s}.person for each statement execute function {s}.person_change()""",
	f"""comment on trigger person_tg on {s}.person is 'A trigger'""",
]


@pytest.fixture(scope="module")
def connection():
	"""
	A connection to the test database that contains the test objects.
	"""
	if not dbname:
		pytest.skip("environment variable LL_POSTSQL_TEST_CONNECT not set")
	db = postsql.connect(dbname)
	try:
		c = db.cursor()
		for sql in setup:
			c.execute(sql)
		yield db
	finally:
		db.rollback()
		db.close()


@pytest.fixture
def db(connection):
	"""
	The connection from the fixture :func:`connection`.

	Each test runs in its own nested transaction that is rolled back afterwards,
	so tests can change the test objects and database errors in one test don't
	affect the following ones.
	"""
	with connection.transaction(force_rollback=True):
		yield connection


def names(objects):
	"""
	Return the names of ``objects`` as a list.
	"""
	return [obj.name for obj in objects]


# The names of all test objects by the name of the ``Connection``/``Schema``
# method that returns them (in the order these methods return them)
expected = dict(
	domains=[
		f'{s}."Id"',
		f'{s}.amount',
	],
	sequences=[
		f'{s}."Order Seq"',
		f'{s}.person_seq',
	],
	tables=[
		f'{s}."Order"',
		f'{s}.person',
	],
	table_columns=[
		f'{s}."Order"."Id"',
		f'{s}."Order"."Person Id"',
		f'{s}."Order".amount',
		f'{s}."Order"."select"',
		f'{s}.person.id',
		f'{s}.person.firstname',
		f'{s}.person.lastname',
		f'{s}.person.email',
		f'{s}.person.age',
		f'{s}.person.created',
	],
	pks=[
		f'{s}."Order"."Order PK"',
		f'{s}.person.person_pk',
	],
	fks=[
		f'{s}."Order"."Order Person FK"',
	],
	unique_constraints=[
		f'{s}."Order"."Order Select UQ"',
		f'{s}.person.person_email_uq',
	],
	check_constraints=[
		f'{s}."Order"."Order Amount CK"',
		f'{s}.person.person_age_ck',
	],
	triggers=[
		f'{s}.person."Order Trigger"',
		f'{s}.person.person_tg',
	],
	views=[
		f'{s}."Order View"',
		f'{s}.person_view',
	],
	view_columns=[
		f'{s}."Order View"."Id"',
		f'{s}."Order View"."select"',
		f'{s}.person_view.id',
		f'{s}.person_view.name',
		f'{s}.person_view.f',
	],
	mviews=[
		f'{s}."Order MView"',
		f'{s}.person_mview',
	],
	mview_columns=[
		f'{s}."Order MView"."Id"',
		f'{s}."Order MView".amount',
		f'{s}.person_mview.id',
		f'{s}.person_mview.lastname',
	],
	functions=[
		f'{s}."F"(integer, character varying, {s}."Id"[], numeric[])',
		f'{s}.f()',
		f'{s}.f(integer)',
		f'{s}.f(text, {s}."Id")',
		f'{s}.person_change()',
		f'{s}.single(timestamp with time zone)',
	],
	procedures=[
		f'{s}.p()',
		f'{s}.p(integer, "char")',
	],
)

expected["constraints"] = sorted(expected["pks"] + expected["fks"] + expected["unique_constraints"] + expected["check_constraints"])
expected["callables"] = sorted(expected["functions"] + expected["procedures"])

# The indexes that have been created explicitly. (:meth:`Connection.indexes`
# currently also returns the indexes that implement unique constraints)
expected_indexes = [
	f'{s}."Order Ix"',
	f'{s}.person_lastname_ix',
]

# The finder methods in an order in which their objects can be created
createorder = [
	"domains", "sequences", "tables", "pks", "unique_constraints", "fks", "check_constraints", "indexes",
	"callables", "views", "mviews", "triggers",
]

columnfinders = ["table_columns", "view_columns", "mview_columns"]


def isconstraintindex(index):
	"""
	Is ``index`` an index that implements a unique constraint?
	"""
	return index.name not in expected_indexes


def schemaobjects(db):
	"""
	Return all test objects (in an order in which they can be created).

	Columns and comments are not included.
	"""
	schema = postsql.Schema((schemaname,), db)
	objects = [schema]
	for finder in createorder:
		for obj in getattr(schema, finder)():
			if not (isinstance(obj, postsql.Index) and isconstraintindex(obj)):
				objects.append(obj)
	return objects


def columns(db):
	"""
	Return the columns of all test tables, views and materialized views.
	"""
	schema = postsql.Schema((schemaname,), db)
	return [column for finder in columnfinders for column in getattr(schema, finder)()]


def missing(obj):
	"""
	Return an object of the same type as ``obj`` that doesn't exist.
	"""
	if isinstance(obj, postsql.CallableObject):
		return obj.__class__((obj.names.schema, obj.names.callable, ("boolean", "boolean", "boolean")), obj.connection)
	parts = list(obj.names)
	parts[-1] = "Does Not Exist"
	return obj.__class__(parts, obj.connection)


def test_quote():
	assert postsql.quote("foo_bar1") == "foo_bar1"
	assert postsql.quote("_foo") == "_foo"
	assert postsql.quote("Foo") == '"Foo"'
	assert postsql.quote("foo.bar") == '"foo.bar"'
	assert postsql.quote("foo bar") == '"foo bar"'
	assert postsql.quote("foo$bar") == '"foo$bar"'
	assert postsql.quote("1foo") == '"1foo"'
	assert postsql.quote('foo"bar') == '"foo""bar"'
	assert postsql.quote("select") == '"select"'
	assert postsql.quote("comment") == "comment"


def test_joinname():
	assert postsql.joinname(["foo"]) == "foo"
	assert postsql.joinname(["foo", "bar"]) == "foo.bar"
	assert postsql.joinname(["Foo.Bar", "order", "baz"]) == '"Foo.Bar"."order".baz'


def test_splitname():
	assert postsql.splitname("foo") == ["foo"]
	assert postsql.splitname("foo.bar") == ["foo", "bar"]
	assert postsql.splitname("Foo.BAR") == ["foo", "bar"]
	assert postsql.splitname('"Foo.Bar"."order".baz') == ["Foo.Bar", "order", "baz"]
	assert postsql.splitname('foo."bar""baz"') == ["foo", 'bar"baz']
	assert postsql.splitname("foo$bar._baz1") == ["foo$bar", "_baz1"]
	# Only ASCII letters are converted to lowercase
	assert postsql.splitname("ÄB") == ["Äb"]


@pytest.mark.parametrize("name", ["", "foo.", ".foo", "foo..bar", 'foo."bar', '"foo"bar', "foo bar", "1foo", '""'])
def test_splitname_malformed(name):
	with pytest.raises(ValueError):
		postsql.splitname(name)


def test_object_names():
	table = postsql.Table('"Foo.Bar".Baz')
	assert table.names == ("Foo.Bar", "baz")
	assert table.names.schema == "Foo.Bar"
	assert table.names.table == "baz"
	assert table.name == '"Foo.Bar".baz'
	assert table == postsql.Table(("Foo.Bar", "baz"))
	assert table == postsql.Table(["Foo.Bar", "baz"])
	assert hash(table) == hash(postsql.Table(("Foo.Bar", "baz")))
	assert postsql.Table(("Foo.Bar", "Baz.Gurk")).name == '"Foo.Bar"."Baz.Gurk"'
	with pytest.raises(TypeError):
		postsql.Table(("foo", "bar", "baz"))
	assert table != postsql.Table('"Foo.Bar"."Baz"')
	assert table != postsql.View('"Foo.Bar".baz')
	assert postsql.Table(table.name) == table


def test_callable_names():
	# Argument types unspecified
	function = postsql.Function('"Foo.Bar".Baz')
	assert function.names == ("Foo.Bar", "baz", None)
	assert function.names.argtypes is None
	assert function.name == '"Foo.Bar".baz'
	assert function == postsql.Function(("Foo.Bar", "baz"))
	assert function == postsql.Function(("Foo.Bar", "baz", None))

	# No arguments
	function = postsql.Function('"Foo.Bar".Baz()')
	assert function.names == ("Foo.Bar", "baz", ())
	assert function.name == '"Foo.Bar".baz()'
	assert function == postsql.Function(("Foo.Bar", "baz", ()))
	assert function == postsql.Function(("Foo.Bar", "baz", []))
	assert function == postsql.Function('"Foo.Bar".baz( )')
	assert function != postsql.Function('"Foo.Bar".baz')

	# With arguments
	function = postsql.Function('"Foo.Bar".Baz(INTEGER,  character   varying , "Foo.Bar"."Id"[], numeric(10, 2), "a,(b" )')
	assert function.names.argtypes == ("integer", "character varying", '"Foo.Bar"."Id"[]', "numeric(10, 2)", '"a,(b"')
	assert function.name == '"Foo.Bar".baz(integer, character varying, "Foo.Bar"."Id"[], numeric(10, 2), "a,(b")'
	assert function == postsql.Function(("Foo.Bar", "baz", ["integer", "character varying", '"Foo.Bar"."Id"[]', "numeric(10, 2)", '"a,(b"']))
	assert hash(function) == hash(postsql.Function(function.name))
	assert postsql.Function(function.name) == function
	assert function != postsql.Function('"Foo.Bar".baz(integer)')
	assert function != postsql.Procedure(function.name)

	# The types are not normalized
	assert postsql.Function("foo.bar(int4)") != postsql.Function("foo.bar(integer)")

	# The comment has the same name
	comment = function.comment()
	assert comment.names == function.names
	assert comment.name == function.name
	assert comment.object() == function
	assert postsql.Procedure.Comment("foo.bar(integer)").names == ("foo", "bar", ("integer",))

	with pytest.raises(TypeError):
		postsql.Function(("foo", "bar", "integer"))
	with pytest.raises(TypeError):
		postsql.Function(("foo", "bar", (), "baz"))


@pytest.mark.parametrize("name", ["foo.bar(", "foo.bar)", "foo.bar(integer", "foo.bar(integer))", "foo.bar((integer)", "foo.bar(integer,)", "foo.bar(,integer)", "foo.bar(integer,,text)", 'foo.bar("integer)', "foo.bar(integer)x", "(integer)", "foo.(integer)"])
def test_callable_names_malformed(name):
	with pytest.raises(ValueError):
		postsql.Function(name)


@pytest.mark.postgres
def test_keywords(db):
	# If this fails, ``postsql._keywords`` must be updated for the Postgres version of the test database
	c = db.cursor()
	c.execute("select word from pg_get_keywords() where catcode != 'U'")
	assert {r.word for r in c} == postsql._keywords


@pytest.mark.postgres
def test_quote_ident(db):
	# Check that we quote identifiers the same way that Postgres does
	identifiers = ["foo", "Foo", "foo bar", "foo.bar", 'foo"bar', "1foo", "foo1", "_foo", "foo$bar", "äöü", *sorted(postsql._keywords), "comment", "name", "type"]
	c = db.cursor()
	c.execute("select i, quote_ident(i) as q from unnest(%s::text[]) as i", [identifiers])
	for r in c:
		assert postsql.quote(r.i) == r.q


@pytest.mark.postgres
def test_connect(db):
	assert isinstance(db, postsql.Connection)
	assert db.state == "OPEN"
	repr(db)
	db.server_version


@pytest.mark.postgres
def test_record(db):
	c = db.cursor()
	c.execute("select 17 as foo, 'gurk' as \"Bar\"")
	r = c.fetchone()
	assert isinstance(r, postsql.Record)
	assert r == (17, "gurk")
	assert r.foo == 17
	assert r.bar == "gurk"
	assert r.BAR == "gurk"
	assert r["foo"] == 17
	assert r[1] == "gurk"
	assert list(r.keys()) == ["foo", "bar"]
	assert list(r.items()) == [("foo", 17), ("bar", "gurk")]
	assert r.get("foo") == 17
	assert r.get("baz", 23) == 23
	assert "foo" in r
	assert "baz" not in r
	assert r.replace(foo=42) == (42, "gurk")
	with pytest.raises(AttributeError):
		r.baz
	repr(r)


@pytest.mark.postgres
@pytest.mark.parametrize("finder", [*expected, "indexes"])
def test_finders(db, finder):
	schema = postsql.Schema((schemaname,), db)

	def check(objects):
		if finder == "indexes":
			assert set(expected_indexes) <= set(names(objects))
		else:
			assert names(objects) == expected[finder]

	objects = list(getattr(db, finder)(schema=schemaname))
	check(objects)
	for obj in objects:
		assert obj.connection is db

	# The method of the schema returns the same objects
	assert list(getattr(schema, finder)()) == objects

	# A list of schema names can be passed too
	check(getattr(db, finder)(schema=[schemaname, "Does Not Exist"]))

	assert list(getattr(db, finder)(schema="Does Not Exist")) == []

	# Without a schema we get the objects of all schemas (but we don't know
	# what's in the other ones), with the exception of internal ones
	allobjects = set(getattr(db, finder)())
	assert set(objects) <= allobjects
	assert set(objects) <= set(getattr(db, finder)(internal=None))
	internalobjects = set(getattr(db, finder)(internal=True))
	assert not internalobjects & allobjects
	assert not {obj.names.schema for obj in internalobjects} & {schemaname, "public"}


@pytest.mark.postgres
def test_finders_name(db):
	assert names(db.tables(schema=schemaname, name="person")) == [f"{s}.person"]
	assert names(db.tables(schema=schemaname, name=["person", "Order"])) == [f'{s}."Order"', f"{s}.person"]
	assert names(db.domains(schema=schemaname, name="Id")) == [f'{s}."Id"']
	assert names(db.sequences(schema=schemaname, name="person_seq")) == [f"{s}.person_seq"]
	assert names(db.views(schema=schemaname, name="person_view")) == [f"{s}.person_view"]
	assert names(db.mviews(schema=schemaname, name="person_mview")) == [f"{s}.person_mview"]
	assert names(db.table_columns(schema=schemaname, tablename="person", columnname="age")) == [f"{s}.person.age"]
	assert names(db.view_columns(schema=schemaname, viewname="person_view", columnname="name")) == [f"{s}.person_view.name"]
	assert names(db.mview_columns(schema=schemaname, viewname="person_mview", columnname="id")) == [f"{s}.person_mview.id"]
	assert names(db.indexes(schema=schemaname, tablename="person", indexname="person_lastname_ix")) == [f"{s}.person_lastname_ix"]
	assert names(db.triggers(schema=schemaname, tablename="person", triggername="person_tg")) == [f"{s}.person.person_tg"]
	assert names(db.pks(schema=schemaname, tablename="person")) == [f"{s}.person.person_pk"]
	assert names(db.fks(schema=schemaname, tablename="person")) == []
	assert names(db.constraints(schema=schemaname, conname="person_age_ck")) == [f"{s}.person.person_age_ck"]
	assert names(db.functions(schema=schemaname, name="f")) == [f"{s}.f()", f"{s}.f(integer)", f'{s}.f(text, {s}."Id")']
	assert names(db.procedures(schema=schemaname, name="p")) == [f"{s}.p()", f'{s}.p(integer, "char")']
	assert names(db.callables(schema=schemaname, name=["p", "single"])) == [f"{s}.p()", f'{s}.p(integer, "char")', f"{s}.single(timestamp with time zone)"]


@pytest.mark.postgres
def test_finders_classes(db):
	schema = postsql.Schema((schemaname,), db)
	classes = dict(
		domains=postsql.Domain,
		sequences=postsql.Sequence,
		tables=postsql.Table,
		table_columns=postsql.Table.Column,
		indexes=postsql.Index,
		pks=postsql.PrimaryKey,
		fks=postsql.ForeignKey,
		unique_constraints=postsql.UniqueConstraint,
		check_constraints=postsql.CheckConstraint,
		triggers=postsql.Trigger,
		views=postsql.View,
		view_columns=postsql.View.Column,
		mviews=postsql.MaterializedView,
		mview_columns=postsql.MaterializedView.Column,
		functions=postsql.Function,
		procedures=postsql.Procedure,
	)
	for (finder, class_) in classes.items():
		for obj in getattr(schema, finder)():
			assert type(obj) is class_
	assert {type(obj) for obj in schema.constraints()} == {postsql.PrimaryKey, postsql.ForeignKey, postsql.UniqueConstraint, postsql.CheckConstraint}
	assert {type(obj) for obj in schema.callables()} == {postsql.Function, postsql.Procedure}


@pytest.mark.postgres
def test_schemas(db):
	schema = postsql.Schema((schemaname,), db)
	assert list(db.schemas(schema=schemaname)) == [schema]
	assert schema in set(db.schemas())
	assert schema in set(db.schemas(internal=None))
	assert schema not in set(db.schemas(internal=True))
	internal = postsql.Schema("pg_catalog")
	assert internal not in set(db.schemas())
	assert internal in set(db.schemas(internal=None))
	assert internal in set(db.schemas(internal=True))
	assert internal.exists(db)


@pytest.mark.postgres
def test_exists(db):
	for obj in [*schemaobjects(db), *columns(db)]:
		repr(obj)
		assert obj.exists()
		address = obj.address()
		assert isinstance(address, obj.Address)
		assert obj.comment().exists()
		assert obj.comment().address() == address

		obj = missing(obj)
		assert not obj.exists()
		with pytest.raises(postsql.SQLObjectNotFoundError):
			obj.address()
		assert not obj.comment().exists()
		with pytest.raises(postsql.SQLObjectNotFoundError):
			obj.comment().address()
		if not isinstance(obj, (postsql.Schema, postsql.ColumnObject)):
			with pytest.raises(postsql.SQLObjectNotFoundError):
				obj.createsql()
		with pytest.raises(postsql.SQLObjectNotFoundError):
			obj.comment().createsql()


@pytest.mark.postgres
def test_addresses_unique(db):
	objects = [*schemaobjects(db), *columns(db)]
	addresses = {tuple(obj.address()) for obj in objects}
	assert len(addresses) == len(objects)


@pytest.mark.postgres
def test_connection_argument(db):
	# An object that has no connection needs one for each method call
	table = postsql.Table((schemaname, "person"))
	assert table.connection is None
	with pytest.raises(TypeError):
		table.exists()
	with pytest.raises(TypeError):
		table.createsql()
	with pytest.raises(TypeError):
		list(table.columns())
	assert table.exists(db)
	assert table.createsql(db) == postsql.Table((schemaname, "person"), db).createsql()
	assert names(table.columns(db)) == expected["table_columns"][4:]

	# The connection is not part of the identity
	assert table == postsql.Table((schemaname, "person"), db)
	assert hash(table) == hash(postsql.Table((schemaname, "person"), db))

	# Related objects get the connection that has been passed
	assert table.schema().connection is None
	assert table.schema(db).connection is db
	assert table.comment(db).connection is db
	assert table.comment(db).object().connection is db
	assert table.comment().object(db).connection is db


@pytest.mark.postgres
def test_navigation(db):
	schema = postsql.Schema((schemaname,), db)
	person = postsql.Table((schemaname, "person"), db)
	order = postsql.Table((schemaname, "Order"), db)

	for obj in schemaobjects(db):
		if obj != schema:
			assert obj.schema() == schema
		assert obj.comment().object() == obj
		assert obj.comment().name == obj.name

	assert names(person.columns()) == expected["table_columns"][4:]
	assert names(order.columns()) == expected["table_columns"][:4]
	for column in person.columns():
		assert column.table() == person
		assert column.comment().object() == column

	assert person.pk() == postsql.PrimaryKey((schemaname, "person", "person_pk"))
	assert order.pk() == postsql.PrimaryKey((schemaname, "Order", "Order PK"))
	assert list(person.fks()) == []
	assert names(order.fks()) == expected["fks"]
	assert names(person.unique_constraints()) == [f"{s}.person.person_email_uq"]
	assert names(person.check_constraints()) == [f"{s}.person.person_age_ck"]
	assert names(order.constraints()) == [f'{s}."Order"."Order Amount CK"', f'{s}."Order"."Order PK"', f'{s}."Order"."Order Person FK"', f'{s}."Order"."Order Select UQ"']
	assert names(person.triggers()) == expected["triggers"]
	assert f"{s}.person_lastname_ix" in names(person.indexes())
	assert f'{s}."Order Ix"' in names(order.indexes())

	for constraint in schema.constraints():
		assert constraint.table() in (person, order)
		assert constraint in set(constraint.table().constraints())
	for trigger in schema.triggers():
		assert trigger.table() == person

	view = postsql.View((schemaname, "person_view"), db)
	assert names(view.columns()) == expected["view_columns"][2:]
	for column in view.columns():
		assert type(column) is postsql.View.Column
		assert column.view() == view

	mview = postsql.MaterializedView((schemaname, "person_mview"), db)
	assert names(mview.columns()) == expected["mview_columns"][2:]
	for column in mview.columns():
		assert type(column) is postsql.MaterializedView.Column
		assert column.view() == mview

	# A table without a primary key
	c = db.cursor()
	c.execute(f"create table {s}.nopk(id integer)")
	assert postsql.Table((schemaname, "nopk"), db).pk() is None


@pytest.mark.postgres
def test_columns(db):
	def info(column):
		return (column.datatype(), column.nullable(), column.default())

	def column(*names):
		return postsql.Table.Column((schemaname, *names), db)

	assert info(column("person", "id")) == (f'{s}."Id"', False, f"""nextval('{s}.person_seq'::regclass)""")
	assert info(column("person", "firstname")) == ("character varying(100)", False, None)
	assert info(column("person", "lastname")) == ("text", True, None)
	assert info(column("person", "age")) == ("integer", True, "42")
	assert info(column("person", "created")) == ("timestamp without time zone", True, "now()")
	assert info(column("Order", "amount")) == (f"{s}.amount", True, None)
	assert info(column("Order", "select")) == ("text", True, None)

	assert postsql.View.Column((schemaname, "person_view", "name"), db).datatype() == "text"
	assert postsql.MaterializedView.Column((schemaname, "person_mview", "lastname"), db).datatype() == "text"

	with pytest.raises(postsql.SQLObjectNotFoundError):
		column("person", "Does Not Exist").datatype()
	with pytest.raises(postsql.SQLObjectNotFoundError):
		column("person", "Does Not Exist").nullable()
	with pytest.raises(postsql.SQLObjectNotFoundError):
		column("person", "Does Not Exist").default()


@pytest.mark.postgres
def test_column_addsql(db):
	column = postsql.Table.Column((schemaname, "person", "firstname"), db)
	assert column.addsql() == f"alter table {s}.person add column firstname character varying(100) not null;"
	assert column.addsql(exists_ok=True) == f"alter table {s}.person add column if not exists firstname character varying(100) not null;"
	assert column.dropsql() == f"alter table {s}.person drop column firstname;"
	assert column.dropsql(missing_ok=True, cascade=True) == f"alter table {s}.person drop column if exists firstname cascade;"

	# Check that the statements work
	c = db.cursor()
	column = postsql.Table.Column((schemaname, "person", "created"), db)
	sql = column.addsql()
	c.execute(column.dropsql())
	assert not column.exists()
	c.execute(sql)
	assert column.exists()
	assert column.datatype() == "timestamp without time zone"


@pytest.mark.postgres
def test_records(db):
	records = list(postsql.Table((schemaname, "person"), db).records())
	assert [(r.firstname, r.lastname) for r in records] == [("Max", "Mustermann"), ("Erika", "Mustermann")]
	assert list(postsql.Table((schemaname, "Order"), db).records()) == []
	records = list(postsql.View((schemaname, "person_view"), db).records())
	assert [(r.name, r.f) for r in records] == [("Max Mustermann", 1), ("Erika Mustermann", 1)]
	records = list(postsql.MaterializedView((schemaname, "person_mview"), db).records())
	assert [r.lastname for r in records] == ["Mustermann", "Mustermann"]


@pytest.mark.postgres
def test_comments(db):
	def comment(class_, *names):
		return class_((schemaname, *names), db).comment().createsql()

	assert comment(postsql.Schema) == f"comment on schema {s} is 'The test schema';"
	assert comment(postsql.Domain, "Id") == f"""comment on domain {s}."Id" is 'An identifier';"""
	assert comment(postsql.Domain, "amount") == f"comment on domain {s}.amount is null;"
	assert comment(postsql.Sequence, "Order Seq") == f"""comment on sequence {s}."Order Seq" is 'Identifiers for orders';"""
	assert comment(postsql.Table, "person") == f"comment on table {s}.person is 'A person';"
	assert comment(postsql.Table, "Order") == f"""comment on table {s}."Order" is\n'An order\nof a person';"""
	assert comment(postsql.Table.Column, "person", "firstname") == f"comment on column {s}.person.firstname is 'The first name';"
	assert comment(postsql.Table.Column, "Order", "Person Id") == f"""comment on column {s}."Order"."Person Id" is 'Who''s order is this?';"""
	assert comment(postsql.PrimaryKey, "person", "person_pk") == f"comment on constraint person_pk on {s}.person is 'The primary key';"
	assert comment(postsql.CheckConstraint, "person", "person_age_ck") == f"comment on constraint person_age_ck on {s}.person is 'No negative age';"
	assert comment(postsql.ForeignKey, "Order", "Order Person FK") == f"""comment on constraint "Order Person FK" on {s}."Order" is 'The person';"""
	assert comment(postsql.UniqueConstraint, "person", "person_email_uq") == f"comment on constraint person_email_uq on {s}.person is null;"
	assert comment(postsql.Index, "Order Ix") == f"""comment on index {s}."Order Ix" is 'An index';"""
	assert comment(postsql.Trigger, "person", "person_tg") == f"comment on trigger person_tg on {s}.person is 'A trigger';"
	assert comment(postsql.View, "person_view") == f"comment on view {s}.person_view is 'A view';"
	assert comment(postsql.View.Column, "person_view", "name") == f"comment on column {s}.person_view.name is 'The full name';"
	assert comment(postsql.MaterializedView, "person_mview") == f"comment on materialized view {s}.person_mview is 'A materialized view';"
	assert comment(postsql.MaterializedView.Column, "person_mview", "lastname") == f"comment on column {s}.person_mview.lastname is 'The last name';"
	assert comment(postsql.Function, "f", ()) == f"comment on function {s}.f() is 'No arguments';"
	assert comment(postsql.Function, "f", ("integer",)) == f"comment on function {s}.f(integer) is 'One argument';"
	assert comment(postsql.Function, "f", ("text", f'{s}."Id"')) == f"""comment on function {s}.f(text, {s}."Id") is null;"""
	assert comment(postsql.Function, "single") == f"comment on function {s}.single is 'Not overloaded';"
	assert comment(postsql.Procedure, "p", ()) == f"comment on procedure {s}.p() is 'No arguments';"

	assert postsql.Table((schemaname, "person"), db).comment().dropsql() == f"comment on table {s}.person is null;"


@pytest.mark.postgres
def test_callables(db):
	def function(*argtypes):
		return postsql.Function((schemaname, "f", argtypes), db)

	# Each overloaded version is an object of its own
	addresses = {function().address(), function("integer").address(), function("text", f'{s}."Id"').address()}
	assert len(addresses) == 3
	assert "select 0" in function().createsql()
	assert "select 1" in function("integer").createsql()
	assert "select 2" in function("text", f'{s}."Id"').createsql()

	# Postgres resolves other spellings of the types
	assert function("int4") != function("integer")
	assert function("int4").exists()
	assert function("int4").address() == function("integer").address()
	assert function("int4").resolve() == function("integer")
	assert function("int").resolve().connection is db
	assert postsql.Function(f"{s}.\"F\"( INT , varchar, {s}.\"Id\" [], numeric[])", db).resolve().name == expected["functions"][0]

	# Only the types of the input arguments count
	assert postsql.Procedure((schemaname, "p", ("integer", '"char"')), db).exists()
	assert not postsql.Procedure((schemaname, "p", ("integer", "text", '"char"')), db).exists()

	# Versions that don't exist
	assert not function("bigint").exists()
	assert not function("no_such_type").exists()
	assert not function("integer", "integer").exists()
	assert not postsql.Function(("Does Not Exist", "f", ()), db).exists()
	with pytest.raises(postsql.SQLObjectNotFoundError):
		function("bigint").resolve()

	# Functions and procedures are different things
	assert not postsql.Procedure((schemaname, "f", ()), db).exists()
	assert not postsql.Function((schemaname, "p", ()), db).exists()

	# Without argument types the name must be unique
	single = postsql.Function((schemaname, "single"), db)
	assert single.exists()
	assert single.resolve().name == f"{s}.single(timestamp with time zone)"
	assert single.address() == single.resolve().address()
	assert single.createsql() == single.resolve().createsql()
	assert single.dropsql() == f"drop function {s}.single;"
	for obj in (postsql.Function((schemaname, "f"), db), postsql.Procedure((schemaname, "p"), db)):
		with pytest.raises(postsql.SQLObjectAmbiguousError):
			obj.exists()
		with pytest.raises(postsql.SQLObjectAmbiguousError):
			obj.address()
		with pytest.raises(postsql.SQLObjectAmbiguousError):
			obj.resolve()
		with pytest.raises(postsql.SQLObjectAmbiguousError):
			obj.createsql()
		with pytest.raises(postsql.SQLObjectAmbiguousError):
			obj.comment().createsql()
	assert not postsql.Function((schemaname, "Does Not Exist"), db).exists()

	# The spelling of the argument types doesn't depend on the search path
	c = db.cursor()
	c.execute(f"set local search_path to {s}, public")
	assert names(db.callables(schema=schemaname)) == expected["callables"]


@pytest.mark.postgres
def test_dropsql(db):
	def dropsql(class_, *names, **kwargs):
		return class_((schemaname, *names), db).dropsql(**kwargs)

	assert dropsql(postsql.Schema) == f"drop schema {s};"
	assert dropsql(postsql.Schema, missing_ok=True, cascade=True) == f"drop schema if exists {s} cascade;"
	assert postsql.Schema("public").dropsql() is None
	assert postsql.Schema("public").createsql() is None
	assert dropsql(postsql.Domain, "Id") == f'drop domain {s}."Id";'
	assert dropsql(postsql.Sequence, "Order Seq", missing_ok=True) == f'drop sequence if exists {s}."Order Seq";'
	assert dropsql(postsql.Table, "person") == f"drop table {s}.person;"
	assert dropsql(postsql.Table.Column, "Order", "Person Id") == f'alter table {s}."Order" drop column "Person Id";'
	assert dropsql(postsql.PrimaryKey, "Order", "Order PK") == f'alter table {s}."Order" drop constraint "Order PK";'
	assert dropsql(postsql.Index, "Order Ix") == f'drop index {s}."Order Ix";'
	assert dropsql(postsql.Trigger, "person", "person_tg") == f"drop trigger person_tg on {s}.person;"
	assert dropsql(postsql.View, "person_view") == f"drop view {s}.person_view;"
	assert dropsql(postsql.MaterializedView, "person_mview") == f"drop materialized view {s}.person_mview;"
	assert dropsql(postsql.Function, "f", ("integer",)) == f"drop function {s}.f(integer);"
	assert dropsql(postsql.Procedure, "p", ()) == f"drop procedure {s}.p();"

	# Check that all the statements work
	c = db.cursor()
	objects = schemaobjects(db)
	for obj in reversed(objects):
		c.execute(obj.dropsql())
	for obj in objects:
		assert not obj.exists()


@pytest.mark.postgres
def test_createsql_roundtrip(db):
	# Drop the complete schema, recreate all the objects from the output of
	# :meth:`createsql` and check that we get what we had before
	def sqls():
		objects = schemaobjects(db)
		sqls = [(obj, obj.createsql()) for obj in objects]
		sqls += [(obj.comment(), obj.comment().createsql()) for obj in [*objects, *columns(db)]]
		return sqls

	def columninfos():
		return [(column, column.datatype(), column.nullable(), column.default()) for column in columns(db)]

	def populated():
		c = db.cursor()
		c.execute("select matviewname, ispopulated from pg_catalog.pg_matviews where schemaname = %s order by 1", [schemaname])
		return [tuple(r) for r in c]

	sqls_before = sqls()
	columninfos_before = columninfos()
	populated_before = populated()
	assert len(sqls_before) > 60

	c = db.cursor()
	c.execute(postsql.Schema((schemaname,), db).dropsql(cascade=True))
	assert list(db.schemas(schema=schemaname)) == []
	for finder in expected:
		assert list(getattr(db, finder)(schema=schemaname)) == []

	for (obj, sql) in sqls_before:
		c.execute(sql)

	for finder in expected:
		assert names(getattr(db, finder)(schema=schemaname)) == expected[finder]
	assert sqls() == sqls_before
	assert columninfos() == columninfos_before
	assert populated() == populated_before


@pytest.mark.postgres
def test_references(db):
	schema = postsql.Schema((schemaname,), db)

	# Objects that belong to the schema directly depend on it ...
	members = (postsql.Domain, postsql.Sequence, postsql.Table, postsql.View, postsql.CallableObject)
	for obj in schemaobjects(db):
		if isinstance(obj, members):
			assert schema in set(obj.references())
			assert schema in set(obj.referencesall())
			assert obj in set(schema.referencedby())

	# ... and can be reached from there
	referencedbyall = set(schema.referencedbyall())
	assert {obj for obj in schemaobjects(db) if isinstance(obj, members)} <= referencedbyall
	assert {obj.names.schema for obj in referencedbyall} == {schemaname}

	# Triggers depend on their table and their function
	function = postsql.Function((schemaname, "person_change", ()))
	table = postsql.Table((schemaname, "person"))
	for trigger in schema.triggers():
		assert set(trigger.references()) == {table, function}
		assert trigger in set(table.referencedby(db))
		assert trigger in set(function.referencedby(db))

	# Comments depend on their object
	for obj in [*schemaobjects(db), *columns(db)]:
		comment = obj.comment()
		assert list(comment.references()) == [obj]
		assert comment in set(obj.referencedby())

	# Routines and columns depend on the domains they use
	domain = postsql.Domain((schemaname, "Id"), db)
	users = {
		postsql.Function((schemaname, "f", ("text", f'{s}."Id"'))),
		postsql.Table.Column((schemaname, "person", "id")),
		postsql.Table.Column((schemaname, "Order", "Person Id")),
	}
	assert users <= set(domain.referencedby())
	for obj in users:
		assert domain in set(obj.references(db))


@pytest.mark.postgres
def test_references_consistency(db):
	# Each dependency must be visible from both sides
	objects = [*schemaobjects(db), *columns(db)]
	objects += [obj.comment() for obj in objects]
	for obj in objects:
		for refobj in obj.references():
			# A foreign key depends on the index of the key it references, but
			# currently such indexes are not handled consistently
			if isinstance(refobj, postsql.Index) and isconstraintindex(refobj):
				continue
			assert obj in set(refobj.referencedby()), f"{obj!r} references {refobj!r}, but not the other way round"
		if not isinstance(obj, postsql.CommentObject):
			for refobj in obj.referencedby():
				assert obj in set(refobj.references()), f"{obj!r} is referenced by {refobj!r}, but not the other way round"
