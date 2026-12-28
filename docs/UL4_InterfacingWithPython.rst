Interfacing with Python
#######################


Exposing attributes
===================

It is possible to expose attributes of a Python object to UL4 templates.
This is done by setting the class attribute ``ul4_attrs``::

	from ll import ul4c

	class Person:
		ul4_attrs = {"firstname", "lastname"}

		def __init__(self, firstname, lastname, age):
			self.firstname = firstname
			self.lastname = lastname
			self.age = age

	p = Person("John", "Doe", 42)

	template = ul4c.Template("<?print p.lastname?>, <?print p.firstname?>")
	print(template.renders(p=p))

This will output ``Doe, John``.

Attributes not in ``ul4_attrs`` will not be visible::

	template = ul4c.Template("<?print p.age?>")
	print(template.renders(p=p))

This will output nothing, as the ``age`` attribute is not visible and thus
``p.age`` returns an ``undefined`` object.


Exposing methods
================

It is also possible to expose methods of a Python object to UL4 templates.
This is done by including the method name in the ``ul4_attrs`` class attribute::

	from ll import ul4c

	class Person:
		ul4_attrs = {"fullname"}

		def __init__(self, firstname, lastname):
			self.firstname = firstname
			self.lastname = lastname

		def fullname(self):
			return self.firstname + " " + self.lastname

	p = Person("John", "Doe")

	template = ul4c.Template("<?print p.fullname()?>")
	print(template.renders(p=p))

This will output ``John Doe``.

Furthermore it's possible to specify that the method needs access to the
rendering context (which stores the local variables and the UL4 call stack)::

	class Person:
		ul4_attrs = {"fullname", "varcount"}

		@ul4c.withcontext
		def varcount(self, context):
			return len(context.vars)


Custom attributes
=================

To customize getting and setting object attributes from UL4 templates the
methods :meth:`ul4_getattr` and :meth:`ul4_setattr` can be implemented::

	from ll import ul4c

	class Person:
		ul4_attrs = {"firstname", "lastname"}

		def __init__(self, firstname, lastname, age):
			self.firstname = firstname
			self.lastname = lastname
			self.age = age

		def ul4_getattr(self, name):
			return getattr(self, name).upper()

	p = Person("John", "Doe", 42)

	template = ul4c.Template("<?print p.lastname?>, <?print p.firstname?>")
	print(template.renders(p=p))

This will output ``DOE, JOHN``.

If the object has an attribute ``ul4_attrs`` :meth:`ul4_getattr` will only be
called for the attributes in ``ul4_attrs``, otherwise :meth:`ul4_getattr` will
be called for all attributes (and should raise an :exc:`AttributeError` for
nonexistent attributes)

Attributes can be made writable by implementing the method :meth:`ul4_setattr`::

	from ll import ul4c

	class Person:
		ul4_attrs = {"firstname", "lastname"}

		def __init__(self, firstname, lastname, age):
			self.firstname = firstname
			self.lastname = lastname
			self.age = age

		def ul4_setattr(self, name, value):
			return setattr(self, name, value.upper())

	p = Person("John", "Doe", 42)

	template = ul4c.Template("<?code p.lastname = 'Doe'?><?print p.lastname?>, <?print p.firstname?>")
	print(template.renders(p=p))

This will output ``DOE, John``.

If the object has an attribute ``ul4_attrs`` :meth:`ul4_setattr` will only be
called for the attributes in ``ul4_attrs``, otherwise :meth:`ul4_setattr` will
be called for all attributes (and should raise an :exc:`AttributeError` for
nonexistent or readonly attributes)

Without a :meth:`ul4_setattr` method, attributes will never be made writable.


.. _UL4_Super:

Overridden templates
====================

UL4 doesn't know how an object finds the templates that are available as its
attributes. An object might search for a template in several places, so that
a template found in one place overrides a template with the same name in a
later place. To give the overriding template access to the overridden one,
such an object can implement the method :meth:`ul4_super`.

The UL4 function ``super(obj)`` calls ``obj.ul4_super(template)``, where
``template`` is the template that contains the call (for a call in a locally
defined template this is the outermost template), and returns the result.
:meth:`ul4_super` should return a view of the object whose attributes are
only searched in the places that come after the place where ``template`` has
been found::

	from ll import ul4c

	class Layers:
		def __init__(self, *templates, start=0, obj=None):
			self.templates = templates
			self.start = start
			self.obj = obj if obj is not None else self

		def ul4_getattr(self, name):
			for template in self.templates[self.start:]:
				if template.name == name:
					return ul4c.BoundTemplate(self.obj, template)
			raise AttributeError(name)

		def ul4_super(self, template):
			start = self.templates.index(template) + 1
			return Layers(*self.templates, start=start, obj=self.obj)

	layers = Layers(
		ul4c.Template("<?ul4 greet(self)?>Hello, <?render super(self).greet()?>!"),
		ul4c.Template("<?ul4 greet(self)?>World"),
	)

	template = ul4c.Template("<?render layers.greet()?>")
	print(template.renders(layers=layers))

This will output ``Hello, World!``.

As the search continues behind the place of the calling template (and not
behind the place of the template that is requested), a template can use
``super(obj)`` for templates with other names too.

Calling ``super`` with an object that has no method :meth:`ul4_super` raises
a :exc:`TypeError`.
