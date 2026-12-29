# License: GPLv3 Copyright: 2010, Kovid Goyal <kovid@kovidgoyal.net>

"""
Created on 23 Sep 2010

@author: charles
"""

import numbers
import os
import re
import string
import sys
import traceback
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from functools import lru_cache, partial
from math import modf
from typing import TYPE_CHECKING, NoReturn, cast

from calibre.constants import DEBUG
from calibre.ebooks.metadata.book.base import field_metadata
from calibre.utils.config import tweaks
from calibre.utils.formatter_functions import StoredObjectType, formatter_functions, function_object_type, get_database
from calibre.utils.icu import strcmp
from calibre.utils.localization import _
from polyglot.builtins import error_message

if TYPE_CHECKING:
    from calibre.db.cache import Cache
    from calibre.db.legacy import LibraryDatabase
    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.utils.formatter_functions import FormatterFunction, FormatterUserFunction

type Expression = Node | list[Expression]
type Token = tuple[int, str] | int
type ScanResult = tuple[list[Token], str]
type Kwargs = Metadata | Mapping[str, object]
type Book = Metadata | Mapping[str, object] | None
type Locals = dict[str, str]
type Funcs = dict[str, FormatterFunction]
type PythonTemplate = Callable[[Book, PythonTemplateContext], object]
type TemplateCache = dict[str, list[Expression] | PythonTemplate]
type BreakReporter = Callable[[str, str, Locals, int], None]
type TemplateErrorReporter = Callable[[Exception, str, Kwargs, Book, str | None], None]
type FormatterState = tuple[
    bool,
    str | None,
    TemplateCache | None,
    Kwargs | None,
    Metadata | None,
    dict[str, str],
    Funcs,
    Locals,
    FormatterFuncsCaller | None,
    PythonTemplateContext | None,
    Cache | LibraryDatabase | None,
]

TEMPLATE_ERROR = _('TEMPLATE ERROR')


def default_template_error_reporter(e: Exception, fmt: str, kwargs: Kwargs, book: Book, column_name: str | None) -> None:
    if DEBUG:
        if tweaks.get('show_stack_traces_in_formatter', False):
            traceback.print_exc()
        if column_name:
            print(f'Error evaluating column {column_name}:', e, file=sys.stderr)


template_error_reporter = default_template_error_reporter


def set_template_error_reporter(callback: TemplateErrorReporter = lambda *a: None) -> None:
    global template_error_reporter
    template_error_reporter = callback


class Node:
    NODE_RVALUE = 1
    NODE_IF = 2
    NODE_ASSIGN = 3
    NODE_FUNC = 4
    NODE_COMPARE_STRING = 5
    NODE_COMPARE_NUMERIC = 6
    NODE_CONSTANT = 7
    NODE_FIELD = 8
    NODE_RAW_FIELD = 9
    NODE_CALL_STORED_TEMPLATE = 10
    NODE_ARGUMENTS = 11
    NODE_FIRST_NON_EMPTY = 12
    NODE_FOR = 13
    NODE_GLOBALS = 14
    NODE_SET_GLOBALS = 15
    NODE_CONTAINS = 16
    NODE_BINARY_LOGOP = 17
    NODE_UNARY_LOGOP = 18
    NODE_BINARY_ARITHOP = 19
    NODE_UNARY_ARITHOP = 20
    NODE_PRINT = 21
    NODE_BREAK = 22
    NODE_CONTINUE = 23
    NODE_RETURN = 24
    NODE_CHARACTER = 25
    NODE_STRCAT = 26
    NODE_BINARY_STRINGOP = 27
    NODE_LOCAL_FUNCTION_DEFINE = 28
    NODE_LOCAL_FUNCTION_CALL = 29
    NODE_RANGE = 30
    NODE_SWITCH = 31
    NODE_SWITCH_IF = 32
    NODE_LIST_COUNT_FIELD = 33
    NODE_WITH = 34
    NODE_FSTRING = 35

    node_type: int

    def __init__(self, line_number: int, name: str) -> None:
        self.my_line_number = line_number
        self.my_node_name = name

    @property
    def node_name(self) -> str:
        return self.my_node_name

    @property
    def line_number(self) -> int:
        return self.my_line_number


class WithNode(Node):
    def __init__(self, line_number: int, book_id: Expression, block: list[Expression]) -> None:
        Node.__init__(self, line_number, 'with ...')
        self.node_type = self.NODE_WITH
        self.book_id = book_id
        self.block = block


class IfNode(Node):
    def __init__(self, line_number: int, condition: Expression, then_part: Sequence[Expression], else_part: Sequence[Expression] | None) -> None:
        Node.__init__(self, line_number, 'if ...')
        self.node_type = self.NODE_IF
        self.condition = condition
        self.then_part = then_part
        self.else_part = else_part


class ForNode(Node):
    def __init__(self, line_number: int, variable: str, list_field_expr: Expression, separator: Expression | None, block: list[Expression]) -> None:
        Node.__init__(self, line_number, 'for ...:')
        self.node_type = self.NODE_FOR
        self.variable = variable
        self.list_field_expr = list_field_expr
        self.separator = separator
        self.block = block


class RangeNode(Node):
    def __init__(
        self,
        line_number: int,
        variable: str,
        start_expr: Expression,
        stop_expr: Expression,
        step_expr: Expression,
        limit_expr: Expression | None,
        block: list[Expression],
    ) -> None:
        Node.__init__(self, line_number, 'for ...:')
        self.node_type = self.NODE_RANGE
        self.variable = variable
        self.start_expr = start_expr
        self.stop_expr = stop_expr
        self.step_expr = step_expr
        self.limit_expr = limit_expr
        self.block = block


class BreakNode(Node):
    def __init__(self, line_number: int) -> None:
        Node.__init__(self, line_number, 'break')
        self.node_type = self.NODE_BREAK


class ContinueNode(Node):
    def __init__(self, line_number: int) -> None:
        Node.__init__(self, line_number, 'continue')
        self.node_type = self.NODE_CONTINUE


class ReturnNode(Node):
    def __init__(self, line_number: int, expr: Expression) -> None:
        Node.__init__(self, line_number, 'return')
        self.expr = expr
        self.node_type = self.NODE_RETURN


class AssignNode(Node):
    def __init__(self, line_number: int, left: str, right: Expression) -> None:
        Node.__init__(self, line_number, 'assign to ' + left)
        self.node_type = self.NODE_ASSIGN
        self.left = left
        self.right = right


class FunctionNode(Node):
    def __init__(self, line_number: int, function_name: str, expression_list: list[list[Expression]]) -> None:
        Node.__init__(self, line_number, function_name + '()')
        self.node_type = self.NODE_FUNC
        self.name = function_name
        self.expression_list = expression_list


class StoredTemplateCallNode(Node):
    def __init__(self, line_number: int, name: str, function: FormatterUserFunction, expression_list: list[list[Expression]] | None) -> None:
        Node.__init__(self, line_number, 'call template: ' + name + '()')
        self.node_type = self.NODE_CALL_STORED_TEMPLATE
        self.name = name
        self.function = function  # instance of the definition class
        self.expression_list = expression_list


class LocalFunctionDefineNode(Node):
    def __init__(self, line_number: int, function_name: str, argument_list: list[AssignNode], block: list[Expression]) -> None:
        Node.__init__(self, line_number, 'define local function' + function_name + '()')
        self.node_type = self.NODE_LOCAL_FUNCTION_DEFINE
        self.name = function_name
        self.argument_list = argument_list
        self.block = block

    def attributes_to_tuple(self) -> tuple[int, list[AssignNode], list[Expression]]:
        return (self.line_number, self.argument_list, self.block)


class LocalFunctionCallNode(Node):
    def __init__(self, line_number: int, name: str, arguments: list[list[Expression]]) -> None:
        Node.__init__(self, line_number, 'call local function: ' + name + '()')
        self.node_type = self.NODE_LOCAL_FUNCTION_CALL
        self.name = name
        self.arguments = arguments


class ArgumentsNode(Node):
    def __init__(self, line_number: int, expression_list: list[AssignNode]) -> None:
        Node.__init__(self, line_number, 'arguments()')
        self.node_type = self.NODE_ARGUMENTS
        self.expression_list = expression_list


class GlobalsNode(Node):
    def __init__(self, line_number: int, expression_list: list[AssignNode]) -> None:
        Node.__init__(self, line_number, 'globals()')
        self.node_type = self.NODE_GLOBALS
        self.expression_list = expression_list


class SetGlobalsNode(Node):
    def __init__(self, line_number: int, expression_list: list[AssignNode]) -> None:
        Node.__init__(self, line_number, 'set_globals()')
        self.node_type = self.NODE_SET_GLOBALS
        self.expression_list = expression_list


class StringCompareNode(Node):
    def __init__(self, line_number: int, operator: str, left: Expression, right: Expression) -> None:
        Node.__init__(self, line_number, 'comparison: ' + operator)
        self.node_type = self.NODE_COMPARE_STRING
        self.operator = operator
        self.left = left
        self.right = right


class StringBinaryNode(Node):
    def __init__(self, line_number: int, operator: str, left: Expression, right: Expression) -> None:
        Node.__init__(self, line_number, 'binary operator: ' + operator)
        self.node_type = self.NODE_BINARY_STRINGOP
        self.operator = operator
        self.left = left
        self.right = right


class NumericCompareNode(Node):
    def __init__(self, line_number: int, operator: str, left: Expression, right: Expression) -> None:
        Node.__init__(self, line_number, 'comparison: ' + operator)
        self.node_type = self.NODE_COMPARE_NUMERIC
        self.operator = operator
        self.left = left
        self.right = right


class LogopBinaryNode(Node):
    def __init__(self, line_number: int, operator: str, left: Expression, right: Expression) -> None:
        Node.__init__(self, line_number, 'binary operator: ' + operator)
        self.node_type = self.NODE_BINARY_LOGOP
        self.operator = operator
        self.left = left
        self.right = right


class LogopUnaryNode(Node):
    def __init__(self, line_number: int, operator: str, expr: Expression) -> None:
        Node.__init__(self, line_number, 'unary operator: ' + operator)
        self.node_type = self.NODE_UNARY_LOGOP
        self.operator = operator
        self.expr = expr


class NumericBinaryNode(Node):
    def __init__(self, line_number: int, operator: str, left: Expression, right: Expression) -> None:
        Node.__init__(self, line_number, 'binary operator: ' + operator)
        self.node_type = self.NODE_BINARY_ARITHOP
        self.operator = operator
        self.left = left
        self.right = right


class NumericUnaryNode(Node):
    def __init__(self, line_number: int, operator: str, expr: Expression) -> None:
        Node.__init__(self, line_number, 'unary operator: ' + operator)
        self.node_type = self.NODE_UNARY_ARITHOP
        self.operator = operator
        self.expr = expr


class ConstantNode(Node):
    def __init__(self, line_number: int, value: str) -> None:
        Node.__init__(self, line_number, 'constant: ' + value)
        self.node_type = self.NODE_CONSTANT
        self.value = value


class VariableNode(Node):
    def __init__(self, line_number: int, name: str) -> None:
        Node.__init__(self, line_number, 'variable: ' + name)
        self.node_type = self.NODE_RVALUE
        self.name = name


class FieldNode(Node):
    def __init__(self, line_number: int, expression: Expression) -> None:
        Node.__init__(self, line_number, 'field()')
        self.node_type = self.NODE_FIELD
        self.expression = expression


class RawFieldNode(Node):
    def __init__(self, line_number: int, expression: Expression, default: Expression | None = None) -> None:
        Node.__init__(self, line_number, 'raw_field()')
        self.node_type = self.NODE_RAW_FIELD
        self.expression = expression
        self.default = default


class FirstNonEmptyNode(Node):
    def __init__(self, line_number: int, expression_list: list[list[Expression]]) -> None:
        Node.__init__(self, line_number, 'first_non_empty()')
        self.node_type = self.NODE_FIRST_NON_EMPTY
        self.expression_list = expression_list


class SwitchNode(Node):
    def __init__(self, line_number: int, expression_list: list[list[Expression]]) -> None:
        Node.__init__(self, line_number, 'first_non_empty()')
        self.node_type = self.NODE_SWITCH
        self.expression_list = expression_list


class SwitchIfNode(Node):
    def __init__(self, line_number: int, expression_list: list[list[Expression]]) -> None:
        Node.__init__(self, line_number, 'switch_if()')
        self.node_type = self.NODE_SWITCH_IF
        self.expression_list = expression_list


class ContainsNode(Node):
    def __init__(self, line_number: int, arguments: list[list[Expression]]) -> None:
        Node.__init__(self, line_number, 'contains()')
        self.node_type = self.NODE_CONTAINS
        self.value_expression = arguments[0]
        self.test_expression = arguments[1]
        self.match_expression = arguments[2]
        self.not_match_expression = arguments[3]


class PrintNode(Node):
    def __init__(self, line_number: int, arguments: list[list[Expression]]) -> None:
        Node.__init__(self, line_number, 'print')
        self.node_type = self.NODE_PRINT
        self.arguments = arguments


class CharacterNode(Node):
    def __init__(self, line_number: int, expression: Expression) -> None:
        Node.__init__(self, line_number, 'character()')
        self.node_type = self.NODE_CHARACTER
        self.expression = expression


class StrcatNode(Node):
    def __init__(self, line_number: int, expression_list: list[list[Expression]]) -> None:
        Node.__init__(self, line_number, 'strcat()')
        self.node_type = self.NODE_STRCAT
        self.expression_list = expression_list


class ListCountFieldNode(Node):
    def __init__(self, line_number: int, expression: Expression) -> None:
        Node.__init__(self, line_number, 'list_count_field()')
        self.node_type = self.NODE_LIST_COUNT_FIELD
        self.expression = expression


class FStringNode(Node):
    def __init__(self, line_number: int, string: Expression) -> None:
        Node.__init__(self, line_number, 'f_string')
        self.node_type = self.NODE_FSTRING
        self.string = string


class _Parser:
    LEX_OP = 1
    LEX_ID = 2
    LEX_CONST = 3
    LEX_EOF = 4
    LEX_STRING_INFIX = 5
    LEX_NUMERIC_INFIX = 6
    LEX_KEYWORD = 7
    LEX_NEWLINE = 8

    def error(self, message: str) -> NoReturn:
        ln = None
        try:
            prev = self.prog[self.lex_pos - 1]
            tval = _('Unknown') if isinstance(prev, int) else "'" + prev[1] + "'"
        except Exception:
            tval = _('Unknown')
        if self.lex_pos > 0 and self.lex_pos < self.prog_len:
            location = tval
            ln = self.line_number
        else:
            location = _('the end of the program')
        if ln:
            raise ValueError(_('{0}: {1} near {2} on line {3}').format('Formatter', message, location, ln))
        else:
            raise ValueError(_('{0}: {1} near {2}').format('Formatter', message, location))

    def check_eol(self) -> None:
        while self.lex_pos < len(self.prog) and self.prog[self.lex_pos] == self.LEX_NEWLINE:
            self.line_number += 1
            self.consume()

    def token(self) -> str | None:
        self.check_eol()
        try:
            token = self.prog[self.lex_pos]
            if isinstance(token, int):
                return None
            self.lex_pos += 1
            return token[1]
        except Exception:
            return None

    def consume(self) -> None:
        self.lex_pos += 1

    def token_op_is(self, op: str) -> bool:
        self.check_eol()
        try:
            token = self.prog[self.lex_pos]
            return not isinstance(token, int) and token[1] == op and token[0] == self.LEX_OP
        except Exception:
            return False

    def token_op_is_string_infix_compare(self) -> bool:
        self.check_eol()
        try:
            token = self.prog[self.lex_pos]
            return not isinstance(token, int) and token[0] == self.LEX_STRING_INFIX
        except Exception:
            return False

    def token_op_is_numeric_infix_compare(self) -> bool:
        self.check_eol()
        try:
            token = self.prog[self.lex_pos]
            return not isinstance(token, int) and token[0] == self.LEX_NUMERIC_INFIX
        except Exception:
            return False

    def token_is_newline(self) -> bool:
        return self.lex_pos < len(self.prog) and self.prog[self.lex_pos] == self.LEX_NEWLINE

    def token_is_id(self) -> bool:
        self.check_eol()
        try:
            token = self.prog[self.lex_pos]
            return not isinstance(token, int) and token[0] == self.LEX_ID
        except Exception:
            return False

    def token_is(self, candidate: str) -> bool:
        self.check_eol()
        try:
            token = self.prog[self.lex_pos]
            return not isinstance(token, int) and token[1] == candidate and token[0] == self.LEX_KEYWORD
        except Exception:
            return False

    def token_is_keyword(self) -> bool:
        self.check_eol()
        try:
            token = self.prog[self.lex_pos]
            return not isinstance(token, int) and token[0] == self.LEX_KEYWORD
        except Exception:
            return False

    def token_is_constant(self) -> bool:
        self.check_eol()
        try:
            token = self.prog[self.lex_pos]
            return not isinstance(token, int) and token[0] == self.LEX_CONST
        except Exception:
            return False

    def token_is_eof(self) -> bool:
        self.check_eol()
        try:
            token = self.prog[self.lex_pos]
            return isinstance(token, int) or token[0] == self.LEX_EOF
        except Exception:
            return True

    def token_text(self) -> str:
        self.check_eol()
        try:
            token = self.prog[self.lex_pos]
            if isinstance(token, int):
                return _("'End of program'")
            return token[1]
        except Exception:
            return _("'End of program'")

    def program(self, parent: TemplateFormatter, funcs: Funcs, prog: ScanResult, local_functions: set[str] | None = None) -> list[Expression]:
        self.line_number = 1
        self.lex_pos = 0
        self.parent = parent
        self.funcs = funcs
        self.func_names = frozenset(set(self.funcs.keys()))
        self.prog = prog[0]
        self.prog_len = len(self.prog)
        self.local_functions = local_functions if local_functions is not None else set()
        if prog[1] != '':
            self.error(_("Failed to scan program. Invalid input '{0}'").format(prog[1]))
        tree = self.expression_list()
        if not self.token_is_eof():
            self.error(_("Expected end of program, found '{0}'").format(self.token_text()))
        return tree

    def expression_list(self) -> list[Expression]:
        expr_list: list[Expression] = []
        while True:
            while self.token_is_newline():
                self.line_number += 1
                self.consume()
            if self.token_is_eof():
                break
            expr_list.append(self.top_expr())
            if self.token_op_is(';'):
                self.consume()
            else:
                break
        return expr_list

    def if_expression(self) -> IfNode:
        self.consume()
        line_number = self.line_number
        condition = self.top_expr()
        if not self.token_is('then'):
            self.error(_("{0} statement: expected '{1}', found '{2}'").format('if', 'then', self.token_text()))
        self.consume()
        then_part = self.expression_list()
        if self.token_is('elif'):
            return IfNode(
                line_number,
                condition,
                then_part,
                [
                    self.if_expression(),
                ],
            )
        if self.token_is('else'):
            self.consume()
            else_part = self.expression_list()
        else:
            else_part = None
        if not self.token_is('fi'):
            self.error(_("{0} statement: expected '{1}', found '{2}'").format('if', 'fi', self.token_text()))
        self.consume()
        return IfNode(line_number, condition, then_part, else_part)

    def for_expression(self) -> ForNode | RangeNode:
        line_number = self.line_number
        self.consume()
        if not self.token_is_id():
            self.error(_("'{0}' statement: expected an identifier").format('for'))
        variable = cast('str', self.token())  # token_is_id() guarantees a token
        if not self.token_is('in'):
            self.error(_("{0} statement: expected '{1}', found '{2}'").format('for', 'in', self.token_text()))
        self.consume()
        if self.token_text() == 'range':
            is_list = False
            self.consume()
            if not self.token_op_is('('):
                self.error(_("{0} statement: expected '(', found '{1}'").format('for', self.token_text()))
            self.consume()
            start_expr = ConstantNode(line_number, '0')
            step_expr = ConstantNode(line_number, '1')
            limit_expr = None
            stop_expr = self.top_expr()
            if self.token_op_is(','):
                self.consume()
                start_expr = stop_expr
                stop_expr = self.top_expr()
                if self.token_op_is(','):
                    self.consume()
                    step_expr = self.top_expr()
                    if self.token_op_is(','):
                        self.consume()
                        limit_expr = self.top_expr()
            if not self.token_op_is(')'):
                self.error(_("{0} statement: expected ')', found '{1}'").format('for', self.token_text()))
            self.consume()
        else:
            is_list = True
            list_expr = self.top_expr()
            if self.token_is('separator'):
                self.consume()
                separator = self.expr()
            else:
                separator = None
        if not self.token_op_is(':'):
            self.error(_("{0} statement: expected '{1}', found '{2}'").format('for', ':', self.token_text()))
        self.consume()
        block = self.expression_list()
        if not self.token_is('rof'):
            self.error(_("{0} statement: expected '{1}', found '{2}'").format('for', 'rof', self.token_text()))
        self.consume()
        if is_list:
            return ForNode(line_number, variable, list_expr, separator, block)
        return RangeNode(line_number, variable, start_expr, stop_expr, step_expr, limit_expr, block)

    def define_function_expression(self) -> LocalFunctionDefineNode:
        self.consume()
        line_number = self.line_number
        if not self.token_is_id():
            self.error(_("'{0}' statement: expected a function name identifier").format('def'))
        function_name = cast('str', self.token())  # token_is_id() guarantees a token
        if function_name in self.local_functions:
            self.error(_("Function name '{0}' is already defined").format(function_name))
        if not self.token_op_is('('):
            self.error(_("'{0}' statement: expected a '('").format('def'))
        self.consume()
        arguments = []
        while not self.token_op_is(')'):
            a = self.top_expr()
            if not isinstance(a, (AssignNode, VariableNode)):
                self.error(_('Parameters to a function must be variables or assignments'))
            if isinstance(a, VariableNode):
                a = AssignNode(line_number, a.name, ConstantNode(self.line_number, ''))
            arguments.append(a)
            if not self.token_op_is(','):
                break
            self.consume()
        t = self.token()
        if t != ')':
            self.error(_("'{0}' statement: expected a ')' at end of argument list").format('def'))
        if not self.token_op_is(':'):
            self.error(_("'{0}' statement: missing ':'").format('def'))
        self.consume()
        block = self.expression_list()
        if not self.token_is('fed'):
            self.error(_("'{0}' statement: missing the closing '{1}'").format('def', 'fed'))
        self.consume()
        self.local_functions.add(function_name)
        return LocalFunctionDefineNode(line_number, function_name, arguments, block)

    def local_call_expression(self, name: str, arguments: list[list[Expression]]) -> LocalFunctionCallNode:
        return LocalFunctionCallNode(self.line_number, name, arguments)

    def with_expression(self) -> WithNode:
        self.consume()
        line_number = self.line_number
        book_id = self.top_expr()
        if not self.token_op_is(':'):
            self.error(_("{0} statement: expected '{1}', found '{2}'").format('with', ':', self.token_text()))
        self.consume()
        block = self.expression_list()
        if not self.token_is('htiw'):
            self.error(_("'{0}' statement: missing the closing '{1}'").format('with', 'htiw'))
        self.consume()
        return WithNode(line_number, book_id, block)

    def call_expression(self, name: str, arguments: list[list[Expression]]) -> StoredTemplateCallNode:
        # expr() only calls this for stored templates, which are FormatterUserFunction instances
        func = cast('FormatterUserFunction', self.funcs[name])
        compiled_func = func.cached_compiled_text
        if compiled_func is None:
            text = func.program_text
            if function_object_type(text) is StoredObjectType.StoredGPMTemplate:
                text = text[len('program:') :]
                compiled_func = _Parser().program(self.parent, self.funcs, self.parent.lex_scanner.scan(text))
            elif function_object_type(text) is StoredObjectType.StoredPythonTemplate:
                text = text[len('python:') :]
                compiled_func = self.parent.compile_python_template(text)
            else:
                self.error(_("A stored template must begin with '{0}' or {1}").format('program:', 'python:'))
            func.cached_compiled_text = compiled_func
        return StoredTemplateCallNode(self.line_number, name, func, arguments)

    def top_expr(self) -> Expression:
        return self.or_expr()

    def or_expr(self) -> Expression:
        left = self.and_expr()
        while self.token_op_is('||'):
            self.consume()
            right = self.and_expr()
            left = LogopBinaryNode(self.line_number, 'or', left, right)
        return left

    def and_expr(self) -> Expression:
        left = self.not_expr()
        while self.token_op_is('&&'):
            self.consume()
            right = self.not_expr()
            left = LogopBinaryNode(self.line_number, 'and', left, right)
        return left

    def not_expr(self) -> Expression:
        if self.token_op_is('!'):
            self.consume()
            return LogopUnaryNode(self.line_number, 'not', self.not_expr())
        return self.string_binary_expr()

    def string_binary_expr(self) -> Expression:
        left = self.compare_expr()
        while self.token_op_is('&'):
            operator = cast('str', self.token())  # the preceding check guarantees a token
            right = self.compare_expr()
            left = StringBinaryNode(self.line_number, operator, left, right)
        return left

    def compare_expr(self) -> Expression:
        left = self.add_subtract_expr()
        if self.token_op_is_string_infix_compare() or self.token_is('in') or self.token_is('inlist') or self.token_is('inlist_field'):
            operator = cast('str', self.token())  # the preceding check guarantees a token
            return StringCompareNode(self.line_number, operator, left, self.add_subtract_expr())
        if self.token_op_is_numeric_infix_compare():
            operator = cast('str', self.token())  # the preceding check guarantees a token
            return NumericCompareNode(self.line_number, operator, left, self.add_subtract_expr())
        return left

    def add_subtract_expr(self) -> Expression:
        left = self.times_divide_expr()
        while self.token_op_is('+') or self.token_op_is('-'):
            operator = cast('str', self.token())  # the preceding check guarantees a token
            right = self.times_divide_expr()
            left = NumericBinaryNode(self.line_number, operator, left, right)
        return left

    def times_divide_expr(self) -> Expression:
        left = self.unary_plus_minus_expr()
        while self.token_op_is('*') or self.token_op_is('/'):
            operator = cast('str', self.token())  # the preceding check guarantees a token
            right = self.unary_plus_minus_expr()
            left = NumericBinaryNode(self.line_number, operator, left, right)
        return left

    def unary_plus_minus_expr(self) -> Expression:
        if self.token_op_is('+'):
            self.consume()
            return NumericUnaryNode(self.line_number, '+', self.unary_plus_minus_expr())
        if self.token_op_is('-'):
            self.consume()
            return NumericUnaryNode(self.line_number, '-', self.unary_plus_minus_expr())
        return self.expr()

    keyword_nodes = {
        'if': (lambda self: None, if_expression),
        'for': (lambda self: None, for_expression),
        'break': (lambda self: self.consume(), lambda self: BreakNode(self.line_number)),
        'continue': (lambda self: self.consume(), lambda self: ContinueNode(self.line_number)),
        'return': (lambda self: self.consume(), lambda self: ReturnNode(self.line_number, self.top_expr())),
        'def': (lambda self: None, define_function_expression),
        'with': (lambda self: None, with_expression),
    }

    # {inlined_function_name: tuple(constraint on number of length, node builder) }
    inlined_function_nodes = {
        'field': (lambda args: len(args) == 1, lambda ln, args: FieldNode(ln, args[0])),
        'raw_field': (lambda args: len(args) == 1, lambda ln, args: RawFieldNode(ln, *args)),
        'test': (lambda args: len(args) == 3, lambda ln, args: IfNode(ln, args[0], (args[1],), (args[2],))),
        'first_non_empty': (lambda args: len(args) >= 1, FirstNonEmptyNode),
        'switch': (lambda args: len(args) >= 3 and (len(args) % 2) == 0, SwitchNode),
        'switch_if': (lambda args: len(args) > 0 and (len(args) % 2) == 1, SwitchIfNode),
        'assign': (
            lambda args: len(args) == 2 and len(args[0]) == 1 and args[0][0].node_type == Node.NODE_RVALUE,
            lambda ln, args: AssignNode(ln, args[0][0].name, args[1]),
        ),
        'contains': (lambda args: len(args) == 4, ContainsNode),
        'character': (lambda args: len(args) == 1, lambda ln, args: CharacterNode(ln, args[0])),
        'print': (lambda _: True, PrintNode),
        'strcat': (lambda _: True, StrcatNode),
        'list_count_field': (lambda args: len(args) == 1, lambda ln, args: ListCountFieldNode(ln, args[0])),
        'f_string': (lambda args: len(args) == 1, lambda ln, args: FStringNode(ln, args[0])),
    }

    def expr(self) -> Expression:
        if self.token_op_is('('):
            self.consume()
            rv = self.expression_list()
            if not self.token_op_is(')'):
                self.error(_("Expected '{0}', found '{1}'").format(')', self.token_text()))
            self.consume()
            return rv

        # Check if we have a keyword-type expression
        if self.token_is_keyword():
            t = self.token_text()
            kw_tuple = self.keyword_nodes.get(t, None)
            if kw_tuple:
                # These are keywords, so there can't be ambiguity between these,
                # ids, and functions.
                kw_tuple[0](self)
                return kw_tuple[1](self)

        # Not a keyword. Check if we have an id reference or a function call
        if self.token_is_id():
            # We have an identifier. Check if it is a shorthand field reference
            line_number = self.line_number
            id_ = cast('str', self.token())  # token_is_id() guarantees a token
            if len(id_) > 1 and id_[0] == '$':
                if id_[1] == '$':
                    return RawFieldNode(line_number, ConstantNode(self.line_number, id_[2:]))
                return FieldNode(line_number, ConstantNode(self.line_number, id_[1:]))

            # Do we have a function call?
            if not self.token_op_is('('):
                # Nope. We must have an lvalue (identifier) or an assignment
                if self.token_op_is('='):
                    # classic assignment statement
                    self.consume()
                    return AssignNode(line_number, id_, self.top_expr())
                return VariableNode(line_number, id_)

            # We have a function.
            # Check if it is a known one. We do this here so error reporting is
            # better, as it can identify the tokens near the problem.
            id_ = id_.strip()
            if id_ not in self.func_names and id_ not in self.local_functions:
                self.error(_('Unknown function {0}').format(id_))

            # Eat the opening paren, parse the argument list, then eat the closing paren
            self.consume()
            arguments = []
            while not self.token_op_is(')'):
                # parse an argument expression (recursive call)
                arguments.append(self.expression_list())
                if not self.token_op_is(','):
                    break
                self.consume()
            t = self.token()
            if t != ')':
                self.error(_("Expected a '{0}' for function call, found '{1}'").format(')', t))

            # Check for an inlined function
            function_tuple = self.inlined_function_nodes.get(id_, None)
            if function_tuple and function_tuple[0](arguments):
                return function_tuple[1](line_number, arguments)
            # More complicated special cases
            if id_ in {'arguments', 'globals', 'set_globals'}:
                new_args = []
                for arg_list in arguments:
                    arg = arg_list[0]
                    if not isinstance(arg, (AssignNode, VariableNode)):
                        self.error(_("Parameters to '{0}' must be variables or assignments").format(id_))
                    if isinstance(arg, VariableNode):
                        arg = AssignNode(line_number, arg.name, ConstantNode(self.line_number, ''))
                    new_args.append(arg)
                if id_ == 'arguments':
                    return ArgumentsNode(line_number, new_args)
                if id_ == 'set_globals':
                    return SetGlobalsNode(line_number, new_args)
                return GlobalsNode(line_number, new_args)
            # Check for calling a local function template
            if id_ in self.local_functions:
                return self.local_call_expression(id_, arguments)
            # Check for calling a stored template
            if id_ in self.func_names and self.funcs[id_].object_type is not StoredObjectType.PythonFunction:
                return self.call_expression(id_, arguments)
            # We must have a reference to a formatter function. Check if
            # the right number of arguments were supplied
            cls = self.funcs[id_]
            if cls.arg_count != -1 and len(arguments) != cls.arg_count:
                self.error(_('Incorrect number of arguments for function {0}').format(id_))
            return FunctionNode(line_number, id_, arguments)
        elif self.token_is_constant():
            # String or number
            return ConstantNode(self.line_number, cast('str', self.token()))  # token_is_constant() guarantees a token
        else:
            # Who knows what?
            self.error(_("Expected an expression, found '{0}'").format(self.token_text()))


class ExecutionBase(Exception):
    def __init__(self, name: str) -> None:
        super().__init__(_('{0} outside of for loop').format(name) if name else '')
        self.value = ''

    def set_value(self, v: str) -> None:
        self.value = v

    def get_value(self) -> str:
        return self.value


class ContinueExecuted(ExecutionBase):
    def __init__(self) -> None:
        super().__init__('continue')


class BreakExecuted(ExecutionBase):
    def __init__(self) -> None:
        super().__init__('break')


class ReturnExecuted(ExecutionBase):
    def __init__(self) -> None:
        super().__init__('return')


class StopException(Exception):
    def __init__(self) -> None:
        super().__init__('Template evaluation stopped')


class PythonTemplateContext:
    def __init__(self) -> None:
        # Set attributes we already know must exist.
        object.__init__(self)
        self.db = None
        self.arguments = None
        self.globals = None
        self.formatter = None
        self.funcs = None
        self.attrs_set = {'db', 'arguments', 'globals', 'funcs'}

    def set_values(self, **kwargs: object) -> None:
        # Create/set attributes from the named parameters. Doing it this way we
        # aren't required to change the signature of this method if/when we add
        # attributes in the future. However, if a user depends upon the
        # existence of some attribute and the context creator doesn't supply it
        # then the user will get an AttributeError exception.
        for k, v in kwargs.items():
            self.attrs_set.add(k)
            setattr(self, k, v)

    @property
    def attributes(self) -> list[str]:
        # return a list of attributes in the context object
        return sorted(self.attrs_set)

    def __str__(self) -> str:
        # return a string of the attribute with values separated by newlines
        attrs = sorted(self.attrs_set)
        ans = OrderedDict()
        for k in attrs:
            ans[k] = getattr(self, k, None)
        return '\n'.join(f'{k}:{v}' for k, v in ans.items())


class FormatterFuncsCaller:
    """
    Provides a convenient solution to call functions loaded in the
    TemplateFormatter. The functions are called using their name as an attribute
    of this class, with an underscore at the end if the name conflicts with a
    Python keyword. If the name contain a illegal character for a attribute
    (like .:-), use getattr(). Example: context.funcs.and_('x', 'y')
    """

    def __init__(self, formatter: TemplateFormatter) -> None:
        if not isinstance(formatter, TemplateFormatter):
            raise TypeError(f'{formatter} is not an instance of TemplateFormatter')
        self.__formatter__ = formatter

    def __getattribute__(self, name: str) -> object:
        if name.startswith('__') and name.endswith('__'):  # return internal special attribute
            try:
                return object.__getattribute__(self, name)
            except Exception:
                pass

        formatter = self.__formatter__
        func_name = ''
        if name.endswith('_') and name[:-1] in formatter.funcs:  # give the priority to the backup name
            func_name = name[:-1]
        elif name in formatter.funcs:
            func_name = name

        if func_name:

            def call(*args: object, **kargs: object) -> object:
                def n(d: object) -> str:
                    return '' if d is None else str(d)

                args = tuple(n(a) for a in args)

                try:
                    if kargs:
                        raise ValueError(_('Keyword arguments are not allowed'))

                    # special function
                    if func_name == 'arguments':
                        raise ValueError(_("Don't call {0}. Instead use {1}").format('arguments()', 'context.arguments'))
                    if func_name == 'globals':
                        raise ValueError(_("Don't call {0}. Instead use {1}").format('globals()', 'context.globals'))
                    if func_name == 'set_globals':
                        raise ValueError(_("Don't call {0}. Instead use {1}").format('set_globals()', "context.globals['name'] = val"))
                    if func_name == 'character':
                        if _Parser.inlined_function_nodes['character'][0](args):
                            rslt = _Interpreter.characters.get(args[0])
                            if rslt is None:
                                raise ValueError(_("Invalid character name '{0}'").format(args[0]))
                        else:
                            raise ValueError(_('Incorrect number of arguments'))
                    else:
                        # built-in/user template functions and Stored GPM/Python templates
                        func = formatter.funcs[func_name]
                        if func.object_type == StoredObjectType.PythonFunction:
                            rslt = func.evaluate(formatter, formatter.kwargs, formatter.book, formatter.locals, *args)  # ty: ignore[invalid-argument-type]
                        else:
                            rslt = formatter._eval_sfm_call(func_name, args, formatter.global_vars)

                except Exception as e:
                    # Change the error message to return the name used in the template
                    e = e.__class__(
                        _('Error in function {0} :: {1}').format(name, re.sub(r'\w+\.evaluate\(\)\s*', '', str(e), count=1))
                    )  # remove UserFunction.evaluate() | Builtin*.evaluate()
                    setattr(e, 'is_internal', True)
                    raise e  # ruff: ignore[verbose-raise]
                return rslt

            return call

        e = AttributeError(_('No function named {!r} exists').format(name))
        setattr(e, 'is_internal', True)
        raise e

    def __dir__(self) -> list[str]:
        return list(set(list(object.__dir__(self)) + list(self.__formatter__.funcs.keys()) + [f + '_' for f in self.__formatter__.funcs.keys()]))


class _Interpreter:
    def error(self, message: str, line_number: int) -> NoReturn:
        m = _('Interpreter: {0} - line number {1}').format(message, line_number)
        raise ValueError(m)

    def program(
        self,
        funcs: Funcs,
        parent: TemplateFormatter,
        prog: Sequence[Expression] | FormatterUserFunction,
        val: str | None,
        is_call: bool = False,
        args: Sequence[str] | None = None,
        global_vars: dict[str, str] | None = None,
        break_reporter: BreakReporter | None = None,
    ) -> str:
        self.parent = parent
        self.parent_kwargs = parent.kwargs
        self.parent_book = parent.book
        self.funcs = funcs
        self.locals: Locals = {'$': val}  # ty: ignore[invalid-assignment]
        self.local_functions: dict[str, LocalFunctionDefineNode] = {}
        self.override_line_number: int | None = None
        self.global_vars = global_vars if isinstance(global_vars, dict) else {}
        if break_reporter:
            self.break_reporter = self.call_break_reporter
            self.real_break_reporter = break_reporter
        else:
            self.break_reporter = None

        try:
            if is_call:
                # prog is an instance of the function definition class
                func = cast('FormatterUserFunction', prog)
                ret = self.do_node_stored_template_call(StoredTemplateCallNode(1, func.name, func, None), args=args)
            else:
                ret = self.expression_list(cast('Sequence[Expression]', prog))
        except ReturnExecuted as e:
            ret = e.get_value()
        return ret

    def call_break_reporter(self, txt: str, val: str, line_number: int) -> None:
        self.real_break_reporter(txt, val, self.locals, self.override_line_number or line_number)

    def expression_list(self, prog: Sequence[Expression]) -> str:
        val = ''
        try:
            for p in prog:
                val = self.expr(p)
        except (BreakExecuted, ContinueExecuted) as e:
            e.set_value(val)
            raise
        return val

    def do_node_with(self, prog: WithNode) -> str:
        line_number = prog.line_number
        parent_book = self.parent_book
        v = None
        try:
            book_id = int(self.expr(prog.book_id))
            if self.break_reporter:
                self.break_reporter("'with': book id ", str(book_id), line_number)
            self.parent_book = self.parent.book = get_database(self.parent_book, 'with statement').new_api.get_proxy_metadata(book_id)
            v = self.expression_list(prog.block)
            if self.break_reporter:
                self.break_reporter("'with': block value", v, line_number)
            return v
        except StopException, ValueError, ExecutionBase:
            raise
        except Exception as e:
            self.error(_("Unhandled exception '{0}'").format(e), line_number)
        finally:
            self.parent_book = self.parent.book = parent_book

    def do_node_if(self, prog: IfNode) -> str:
        line_number = prog.line_number
        test_part = self.expr(prog.condition)
        if self.break_reporter:
            self.break_reporter("'if': condition value", test_part, line_number)
        if test_part:
            v = self.expression_list(prog.then_part)
            if self.break_reporter:
                self.break_reporter("'if': then-block value", v, line_number)
            return v
        elif prog.else_part:
            v = self.expression_list(prog.else_part)
            if self.break_reporter:
                self.break_reporter("'if': else-block value", v, line_number)
            return v
        return ''

    def do_node_for(self, prog: ForNode) -> str:
        line_number = prog.line_number
        try:
            separator = ',' if prog.separator is None else self.expr(prog.separator)
            v = prog.variable
            f = self.expr(prog.list_field_expr)
            res = getattr(self.parent_book, f, f)
            if callable(res):
                # f is the name of a method of the book, not a field, so use it
                # as a literal list
                res = f
            ret = ''
            if res is not None:
                if isinstance(res, str):
                    res = [r.strip() for r in res.split(separator) if r.strip()]
                elif not isinstance(res, Iterable):
                    # Fields such as rating or a date are a single item. Convert
                    # it to a string in the same way as $$field does
                    res = [str(res)]
                if self.break_reporter:
                    self.break_reporter("'for' list value", separator.join(res), line_number)
                try:
                    for x in res:
                        try:
                            self.locals[v] = x
                            ret = self.expression_list(prog.block)
                        except ContinueExecuted as e:
                            ret = e.get_value()
                except BreakExecuted as e:
                    ret = e.get_value()
                if self.break_reporter:
                    self.break_reporter("'for' block value", ret, line_number)
            elif self.break_reporter:
                # The field has no value, for example a book without a series
                self.break_reporter("'for' list value", '', line_number)
            return ret
        except StopException, ValueError, ExecutionBase:
            raise
        except Exception as e:
            self.error(_("Unhandled exception '{0}'").format(e), line_number)

    def do_node_range(self, prog: RangeNode) -> str:
        line_number = prog.line_number
        try:
            try:
                start_val = int(self.float_deal_with_none(self.expr(prog.start_expr)))
            except ValueError:
                self.error(_('{0}: {1} must be an integer').format('for', 'start'), line_number)
            try:
                stop_val = int(self.float_deal_with_none(self.expr(prog.stop_expr)))
            except ValueError:
                self.error(_('{0}: {1} must be an integer').format('for', 'stop'), line_number)
            try:
                step_val = int(self.float_deal_with_none(self.expr(prog.step_expr)))
            except ValueError:
                self.error(_('{0}: {1} must be an integer').format('for', 'step'), line_number)
            try:
                limit_val = 1000 if prog.limit_expr is None else int(self.float_deal_with_none(self.expr(prog.limit_expr)))
            except ValueError:
                self.error(_('{0}: {1} must be an integer').format('for', 'limit'), line_number)
            var = prog.variable
            if self.break_reporter:
                self.break_reporter("'for': start value", str(start_val), line_number)
                self.break_reporter("'for': stop value", str(stop_val), line_number)
                self.break_reporter("'for': step value", str(step_val), line_number)
                self.break_reporter("'for': limit value", str(limit_val), line_number)
            ret = ''
            try:
                range_gen = range(start_val, stop_val, step_val)
                if len(range_gen) > limit_val:
                    self.error(
                        _('{0}: the range length ({1}) is larger than the limit ({2})').format('for', str(len(range_gen)), str(limit_val)),
                        line_number,
                    )
                for x in (str(x) for x in range_gen):
                    try:
                        if self.break_reporter:
                            self.break_reporter(f"'for': assign to loop index '{var}'", x, line_number)
                        self.locals[var] = x
                        ret = self.expression_list(prog.block)
                    except ContinueExecuted as e:
                        ret = e.get_value()
            except BreakExecuted as e:
                ret = e.get_value()
            if self.break_reporter:
                self.break_reporter("'for' block value", ret, line_number)
            return ret
        except StopException, ValueError, ExecutionBase:
            raise
        except Exception as e:
            self.error(_("Unhandled exception '{0}'").format(e), line_number)

    def do_node_rvalue(self, prog: VariableNode) -> str:
        try:
            if self.break_reporter:
                self.break_reporter(prog.node_name, self.locals[prog.name], prog.line_number)
            return self.locals[prog.name]
        except Exception:
            self.error(_("Unknown identifier '{0}'").format(prog.name), prog.line_number)

    def do_node_func(self, prog: FunctionNode) -> str:
        args = []
        for arg in prog.expression_list:
            # evaluate the expression (recursive call)
            args.append(self.expr(arg))
        # Evaluate the function.
        id_ = prog.name.strip()
        cls = self.funcs[id_]
        res = cls.eval_(self.parent, self.parent_kwargs, self.parent_book, self.locals, *args)
        if self.break_reporter:
            self.break_reporter(prog.node_name, res, prog.line_number)  # ty: ignore[invalid-argument-type]
        return res  # ty: ignore[invalid-explicit-return]

    def do_node_stored_template_call(self, prog: StoredTemplateCallNode, args: Sequence[str] | None = None) -> str:
        if self.break_reporter:
            self.break_reporter(prog.node_name, _('before evaluating arguments'), prog.line_number)
        if args is None:
            args = []
            for arg in prog.expression_list:  # ty: ignore[not-iterable]
                # evaluate the expression (recursive call)
                args.append(self.expr(arg))
        saved_locals = self.locals
        saved_local_functions = self.local_functions
        self.locals = {}
        self.local_functions = {}
        for dex, v in enumerate(args):
            self.locals['*arg_' + str(dex)] = v
        if self.break_reporter:
            self.break_reporter(prog.node_name, _('after evaluating arguments'), prog.line_number)
            saved_line_number = self.override_line_number
            self.override_line_number = self.override_line_number or prog.line_number
        else:
            saved_line_number = None
        try:
            if function_object_type(prog.function.program_text) is StoredObjectType.StoredGPMTemplate:
                val = self.expression_list(prog.function.cached_compiled_text)  # ty: ignore[invalid-argument-type]
            else:
                val = self.parent._run_python_template(prog.function.cached_compiled_text, args)  # ty: ignore[invalid-argument-type]
        except ReturnExecuted as e:
            val = e.get_value()
        self.override_line_number = saved_line_number
        self.locals = saved_locals
        self.local_functions = saved_local_functions
        if self.break_reporter:
            self.break_reporter(prog.node_name + _(' returned value'), val, prog.line_number)
        return val

    def do_node_local_function_define(self, prog: LocalFunctionDefineNode) -> str:
        if self.break_reporter:
            self.break_reporter(prog.node_name, '', prog.line_number)
        self.local_functions[prog.name] = prog
        return ''

    def do_node_local_function_call(self, prog: LocalFunctionCallNode) -> str:
        if self.break_reporter:
            self.break_reporter(prog.node_name, _('before evaluating arguments'), prog.line_number)
        line_number, argument_list, block = self.local_functions[prog.name].attributes_to_tuple()
        if len(prog.arguments) > len(argument_list):
            self.error(
                _('Function {0}: argument count mismatch -- {1} given, at most {2} required').format(prog.name, len(prog.arguments), len(argument_list)),
                prog.line_number,
            )
        new_locals = {}
        for i, arg in enumerate(argument_list):
            if len(prog.arguments) > i:
                new_locals[arg.left] = self.expr(prog.arguments[i])
            else:
                new_locals[arg.left] = self.expr(arg.right)
        saved_locals = self.locals
        self.locals = new_locals
        if self.break_reporter:
            self.break_reporter(prog.node_name, _('after evaluating arguments'), prog.line_number)
            saved_line_number = self.override_line_number
            self.override_line_number = self.override_line_number or line_number
        else:
            saved_line_number = None
        try:
            val = self.expr(block)
        except ReturnExecuted as e:
            val = e.get_value()
        finally:
            self.locals = saved_locals
            self.override_line_number = saved_line_number
        if self.break_reporter:
            self.break_reporter(prog.node_name + _(' returned value'), val, prog.line_number)
        return val

    def do_node_arguments(self, prog: ArgumentsNode) -> str:
        for dex, arg in enumerate(prog.expression_list):
            # Only evaluate the default expression if the argument was not passed in
            key = '*arg_' + str(dex)
            self.locals[arg.left] = self.locals[key] if key in self.locals else self.expr(arg.right)
        if self.break_reporter:
            self.break_reporter(prog.node_name, '', prog.line_number)
        return ''

    def do_node_globals(self, prog: GlobalsNode) -> str:
        res = ''
        for arg in prog.expression_list:
            # Only evaluate the default expression if the global does not exist
            res = self.locals[arg.left] = self.global_vars[arg.left] if arg.left in self.global_vars else self.expr(arg.right)
        if self.break_reporter:
            self.break_reporter(prog.node_name, res, prog.line_number)
        return res

    def do_node_set_globals(self, prog: SetGlobalsNode) -> str:
        res = ''
        for arg in prog.expression_list:
            # Only evaluate the default expression if the local variable does not exist
            res = self.global_vars[arg.left] = self.locals[arg.left] if arg.left in self.locals else self.expr(arg.right)
        if self.break_reporter:
            self.break_reporter(prog.node_name, res, prog.line_number)
        return res

    def do_node_constant(self, prog: ConstantNode) -> str:
        if self.break_reporter:
            self.break_reporter(prog.node_name, prog.value, prog.line_number)
        return prog.value

    def do_node_field(self, prog: FieldNode) -> str:
        try:
            name = self.expr(prog.expression)
            try:
                res = self.parent.get_value(name, [], self.parent_kwargs)  # ty: ignore[invalid-argument-type]
                if self.break_reporter:
                    self.break_reporter(prog.node_name, res, prog.line_number)
                return res
            except StopException:
                raise
            except Exception:
                self.error(_("Unknown field '{0}'").format(name), prog.line_number)
        except StopException, ValueError, ExecutionBase:
            raise
        except Exception:
            self.error(_("Unknown field '{0}'").format('internal parse error'), prog.line_number)

    def do_node_raw_field(self, prog: RawFieldNode) -> str:
        try:
            name = self.expr(prog.expression)
            # grouped search terms (which map to lists) are not valid here
            name = cast('str', field_metadata.search_term_to_field_key(name))
            res = getattr(self.parent_book, name, None)
            if res is None and prog.default is not None:
                res = self.expr(prog.default)
                if self.break_reporter:
                    self.break_reporter(prog.node_name, res, prog.line_number)
                return res
            if res is not None:
                if isinstance(res, list):
                    fm = self.parent_book.metadata_for_field(name)  # ty: ignore[missing-union-attribute]
                    if fm is None:
                        res = ', '.join(res)
                    else:
                        res = fm['is_multiple']['list_to_ui'].join(res)
                else:
                    res = str(res)
            else:
                res = str(res)  # Should be the string "None"
            if self.break_reporter:
                self.break_reporter(prog.node_name, res, prog.line_number)
            return res
        except StopException, ValueError, ExecutionBase:
            raise
        except Exception:
            self.error(_("Unknown field '{0}'").format('internal parse error'), prog.line_number)

    def do_node_assign(self, prog: AssignNode) -> str:
        t = self.expr(prog.right)
        self.locals[prog.left] = t
        if self.break_reporter:
            self.break_reporter(prog.node_name, t, prog.line_number)
        return t

    def do_node_first_non_empty(self, prog: FirstNonEmptyNode) -> str:
        for expr in prog.expression_list:
            v = self.expr(expr)
            if v:
                if self.break_reporter:
                    self.break_reporter(prog.node_name, v, prog.line_number)
                return v
        if self.break_reporter:
            self.break_reporter(prog.node_name, '', prog.line_number)
        return ''

    def do_node_switch(self, prog: SwitchNode) -> str:
        val = self.expr(prog.expression_list[0])
        for i in range(1, len(prog.expression_list) - 1, 2):
            v = self.expr(prog.expression_list[i])
            if re.search(v, val, flags=re.IGNORECASE):
                res = self.expr(prog.expression_list[i + 1])
                if self.break_reporter:
                    self.break_reporter(prog.node_name, res, prog.line_number)
                return res
        res = self.expr(prog.expression_list[-1])
        if self.break_reporter:
            self.break_reporter(prog.node_name, res, prog.line_number)
        return res

    def do_node_switch_if(self, prog: SwitchIfNode) -> str:
        for i in range(0, len(prog.expression_list) - 1, 2):
            tst = self.expr(prog.expression_list[i])
            if self.break_reporter:
                self.break_reporter('switch_if(): test expr', tst, prog.line_number)
            if tst:
                res = self.expr(prog.expression_list[i + 1])
                if self.break_reporter:
                    self.break_reporter('switch_if(): value expr', res, prog.line_number)
                return res
        res = self.expr(prog.expression_list[-1])
        if self.break_reporter:
            self.break_reporter('switch_if(): default expr', res, prog.line_number)
        return res

    def do_node_strcat(self, prog: StrcatNode) -> str:
        res = ''.join([self.expr(expr) for expr in prog.expression_list])
        if self.break_reporter:
            self.break_reporter(prog.node_name, res, prog.line_number)
        return res

    def do_node_f_string(self, prog: FStringNode) -> str:
        def repl(mo: re.Match[str]) -> str:
            p = self.parent.gpm_parser.program(
                self.parent,
                self.funcs,
                self.parent.lex_scanner.scan(mo.group()[1:-1]),
                local_functions=set(self.local_functions),
            )
            return self.expr(p)

        return str(re.sub(r'\{.*?\}', repl, self.expr(prog.string)))

    def list_field_value(self, name: str) -> object:
        res = getattr(self.parent_book, name, None)
        if res is None and name in field_metadata and field_metadata[name]['is_multiple']:
            # Some multi-valued fields such as formats are None when empty
            return ()
        return res

    def do_node_list_count_field(self, prog: ListCountFieldNode) -> str:
        # grouped search terms (which map to lists) are not valid here
        name = cast('str', field_metadata.search_term_to_field_key(self.expr(prog.expression)))
        res = self.list_field_value(name)
        if res is None or not isinstance(res, (list, tuple, set, dict)):
            self.error(_("Field '{0}' is either not a field or not a list").format(name), prog.line_number)
        ans = str(len(res))
        if self.break_reporter:
            self.break_reporter(prog.node_name, ans, prog.line_number)
        return ans

    def do_node_break(self, prog: BreakNode) -> NoReturn:
        if self.break_reporter:
            self.break_reporter(prog.node_name, '', prog.line_number)
        raise BreakExecuted()

    def do_node_continue(self, prog: ContinueNode) -> NoReturn:
        if self.break_reporter:
            self.break_reporter(prog.node_name, '', prog.line_number)
        raise ContinueExecuted()

    def do_node_return(self, prog: ReturnNode) -> NoReturn:
        v = self.expr(prog.expr)
        if self.break_reporter:
            self.break_reporter(prog.node_name, v, prog.line_number)
        e = ReturnExecuted()
        e.set_value(v)
        raise e

    def do_node_contains(self, prog: ContainsNode) -> str:
        v = self.expr(prog.value_expression)
        t = self.expr(prog.test_expression)
        if re.search(t, v, flags=re.IGNORECASE):
            res = self.expr(prog.match_expression)
        else:
            res = self.expr(prog.not_match_expression)
        if self.break_reporter:
            self.break_reporter(prog.node_name, res, prog.line_number)
        return res

    INFIX_STRING_COMPARE_OPS = {
        '==': lambda x, y: strcmp(x, y) == 0,
        '!=': lambda x, y: strcmp(x, y) != 0,
        '<': lambda x, y: strcmp(x, y) < 0,
        '<=': lambda x, y: strcmp(x, y) <= 0,
        '>': lambda x, y: strcmp(x, y) > 0,
        '>=': lambda x, y: strcmp(x, y) >= 0,
        'in': lambda x, y: re.search(x, y, flags=re.IGNORECASE),
        'inlist': lambda x, y: list(filter(partial(re.search, x, flags=re.IGNORECASE), [v.strip() for v in y.split(',') if v.strip()])),
    }

    def do_inlist_field(self, left: str, right: str, prog: StringCompareNode) -> str:
        res = self.list_field_value(right)
        if res is None or not isinstance(res, (list, tuple, set, dict)):
            self.error(_("Field '{0}' is either not a field or not a list").format(right), prog.line_number)
        pat = re.compile(left, flags=re.IGNORECASE)
        if isinstance(res, dict):  # identifiers
            for k, v in res.items():
                if re.search(pat, f'{k}:{v}'):
                    return '1'
        else:
            for v in res:
                if re.search(pat, v):
                    return '1'
        return ''

    def do_node_string_infix(self, prog: StringCompareNode) -> str:
        try:
            left = self.expr(prog.left)
            right = self.expr(prog.right)
            try:
                res = '1' if self.INFIX_STRING_COMPARE_OPS[prog.operator](left, right) else ''
            except KeyError:
                if prog.operator == 'inlist_field':
                    res = self.do_inlist_field(left, right, prog)
                else:
                    raise
            if self.break_reporter:
                self.break_reporter(prog.node_name, res, prog.line_number)
            return res
        except StopException, ValueError, ExecutionBase:
            raise
        except Exception:
            self.error(_("Error during string comparison: operator '{0}'").format(prog.operator), prog.line_number)

    INFIX_NUMERIC_COMPARE_OPS = {
        '==#': lambda x, y: x == y,
        '!=#': lambda x, y: x != y,
        '<#': lambda x, y: x < y,
        '<=#': lambda x, y: x <= y,
        '>#': lambda x, y: x > y,
        '>=#': lambda x, y: x >= y,
    }

    def float_deal_with_none(self, v: str | None) -> float:
        # Undefined values and the string 'None' are assumed to be zero.
        # The reason for string 'None': raw_field returns it for undefined values
        return float(v if v and v != 'None' else 0)

    def do_node_numeric_infix(self, prog: NumericCompareNode) -> str:
        try:
            left = self.float_deal_with_none(self.expr(prog.left))
            right = self.float_deal_with_none(self.expr(prog.right))
            res = '1' if self.INFIX_NUMERIC_COMPARE_OPS[prog.operator](left, right) else ''
            if self.break_reporter:
                self.break_reporter(prog.node_name, res, prog.line_number)
            return res
        except StopException, ValueError, ExecutionBase:
            raise
        except Exception:
            self.error(_("Value used in comparison is not a number: operator '{0}'").format(prog.operator), prog.line_number)

    LOGICAL_BINARY_OPS = {
        'and': lambda self, x, y: self.expr(x) and self.expr(y),
        'or': lambda self, x, y: self.expr(x) or self.expr(y),
    }

    def do_node_logop(self, prog: LogopBinaryNode) -> str:
        try:
            res = '1' if self.LOGICAL_BINARY_OPS[prog.operator](self, prog.left, prog.right) else ''
            if self.break_reporter:
                self.break_reporter(prog.node_name, res, prog.line_number)
            return res
        except StopException, ValueError, ExecutionBase:
            raise
        except Exception:
            self.error(_("Error during operator evaluation: operator '{0}'").format(prog.operator), prog.line_number)

    LOGICAL_UNARY_OPS = {
        'not': lambda x: not x,
    }

    def do_node_logop_unary(self, prog: LogopUnaryNode) -> str:
        try:
            expr = self.expr(prog.expr)
            res = '1' if self.LOGICAL_UNARY_OPS[prog.operator](expr) else ''
            if self.break_reporter:
                self.break_reporter(prog.node_name, res, prog.line_number)
            return res
        except StopException, ValueError, ExecutionBase:
            raise
        except Exception:
            self.error(_("Error during operator evaluation: operator '{0}'").format(prog.operator), prog.line_number)

    ARITHMETIC_BINARY_OPS = {
        '+': lambda x, y: x + y,
        '-': lambda x, y: x - y,
        '*': lambda x, y: x * y,
        '/': lambda x, y: x / y,
    }

    def do_node_binary_arithop(self, prog: NumericBinaryNode) -> str:
        try:
            answer = self.ARITHMETIC_BINARY_OPS[prog.operator](
                self.float_deal_with_none(self.expr(prog.left)), self.float_deal_with_none(self.expr(prog.right))
            )
            res = str(answer if modf(answer)[0] != 0 else int(answer))
            if self.break_reporter:
                self.break_reporter(prog.node_name, res, prog.line_number)
            return res
        except StopException, ValueError, ExecutionBase:
            raise
        except Exception:
            self.error(_("Error during operator evaluation: operator '{0}'").format(prog.operator), prog.line_number)

    ARITHMETIC_UNARY_OPS = {
        '+': lambda x: x,
        '-': lambda x: -x,
    }

    def do_node_unary_arithop(self, prog: NumericUnaryNode) -> str:
        try:
            expr = self.ARITHMETIC_UNARY_OPS[prog.operator](float(self.expr(prog.expr)))
            res = str(expr if modf(expr)[0] != 0 else int(expr))
            if self.break_reporter:
                self.break_reporter(prog.node_name, res, prog.line_number)
            return res
        except StopException, ValueError, ExecutionBase:
            raise
        except Exception:
            self.error(_("Error during operator evaluation: operator '{0}'").format(prog.operator), prog.line_number)

    def do_node_stringops(self, prog: StringBinaryNode) -> str:
        try:
            res = self.expr(prog.left) + self.expr(prog.right)
            if self.break_reporter:
                self.break_reporter(prog.node_name, res, prog.line_number)
            return res
        except StopException, ValueError, ExecutionBase:
            raise
        except Exception:
            self.error(_("Error during operator evaluation: operator '{0}'").format(prog.operator), prog.line_number)

    characters = {
        'return': '\r',
        'newline': '\n',
        'tab': '\t',
        'backslash': '\\',
    }

    def do_node_character(self, prog: CharacterNode) -> str:
        key = self.expr(prog.expression)
        ret = self.characters.get(key, None)
        if ret is None:
            self.error(_("Function {0}: invalid character name '{1}").format('character', key), prog.line_number)
        if self.break_reporter:
            self.break_reporter(prog.node_name, ret, prog.line_number)
        return ret

    def do_node_print(self, prog: PrintNode) -> str:
        res: list[str] = []
        for arg in prog.arguments:
            res.append(self.expr(arg))
        print(res)
        return res[0] if res else ''

    NODE_OPS = {
        Node.NODE_IF: do_node_if,
        Node.NODE_ASSIGN: do_node_assign,
        Node.NODE_CONSTANT: do_node_constant,
        Node.NODE_RVALUE: do_node_rvalue,
        Node.NODE_FUNC: do_node_func,
        Node.NODE_FIELD: do_node_field,
        Node.NODE_RAW_FIELD: do_node_raw_field,
        Node.NODE_COMPARE_STRING: do_node_string_infix,
        Node.NODE_COMPARE_NUMERIC: do_node_numeric_infix,
        Node.NODE_ARGUMENTS: do_node_arguments,
        Node.NODE_CALL_STORED_TEMPLATE: do_node_stored_template_call,
        Node.NODE_FIRST_NON_EMPTY: do_node_first_non_empty,
        Node.NODE_SWITCH: do_node_switch,
        Node.NODE_SWITCH_IF: do_node_switch_if,
        Node.NODE_FOR: do_node_for,
        Node.NODE_RANGE: do_node_range,
        Node.NODE_GLOBALS: do_node_globals,
        Node.NODE_SET_GLOBALS: do_node_set_globals,
        Node.NODE_CONTAINS: do_node_contains,
        Node.NODE_BINARY_LOGOP: do_node_logop,
        Node.NODE_UNARY_LOGOP: do_node_logop_unary,
        Node.NODE_BINARY_ARITHOP: do_node_binary_arithop,
        Node.NODE_UNARY_ARITHOP: do_node_unary_arithop,
        Node.NODE_PRINT: do_node_print,
        Node.NODE_BREAK: do_node_break,
        Node.NODE_CONTINUE: do_node_continue,
        Node.NODE_RETURN: do_node_return,
        Node.NODE_CHARACTER: do_node_character,
        Node.NODE_STRCAT: do_node_strcat,
        Node.NODE_BINARY_STRINGOP: do_node_stringops,
        Node.NODE_LOCAL_FUNCTION_DEFINE: do_node_local_function_define,
        Node.NODE_LOCAL_FUNCTION_CALL: do_node_local_function_call,
        Node.NODE_LIST_COUNT_FIELD: do_node_list_count_field,
        Node.NODE_WITH: do_node_with,
        Node.NODE_FSTRING: do_node_f_string,
    }

    def expr(self, prog: Expression) -> str:
        try:
            if isinstance(prog, list):
                return self.expression_list(prog)
            return self.NODE_OPS[prog.node_type](self, prog)  # ty: ignore[invalid-argument-type]
        except ValueError, ExecutionBase, StopException:
            raise
        except Exception as e:
            if DEBUG:
                traceback.print_exc()
            self.error(_("Internal error evaluating an expression: '{0}'").format(str(e)), getattr(prog, 'line_number', 0))


@lru_cache(maxsize=2)
def args_scanner() -> re.Scanner:  # type: ignore
    return re.Scanner([  # type: ignore
        (r',', lambda x, t: ''),
        (r'.*?(?:(?<!\\),)', lambda x, t: t[:-1]),
        (r'.*?\)', lambda x, t: t[:-1]),
    ])


@lru_cache(maxsize=2)
def cached_lex_scanner() -> re.Scanner:  # type: ignore
    return re.Scanner(  # type: ignore
        [
            (r'(?:==#|!=#|<=#|<#|>=#|>#)', lambda x, t: (_Parser.LEX_NUMERIC_INFIX, t)),
            (r'(?:==|!=|<=|<|>=|>)', lambda x, t: (_Parser.LEX_STRING_INFIX, t)),
            (r'(?:if|then|else|elif|fi)\b', lambda x, t: (_Parser.LEX_KEYWORD, t)),
            (r'(?:for|in|rof|separator)\b', lambda x, t: (_Parser.LEX_KEYWORD, t)),
            (r'(?:separator|limit)\b', lambda x, t: (_Parser.LEX_KEYWORD, t)),
            (r'(?:def|fed|continue)\b', lambda x, t: (_Parser.LEX_KEYWORD, t)),
            (r'(?:return|inlist|break)\b', lambda x, t: (_Parser.LEX_KEYWORD, t)),
            (r'(?:inlist_field)\b', lambda x, t: (_Parser.LEX_KEYWORD, t)),
            (r'(?:with|htiw)\b', lambda x, t: (_Parser.LEX_KEYWORD, t)),
            (r'(?:\|\||&&|!|{|})', lambda x, t: (_Parser.LEX_OP, t)),
            (r'[(),=;:\+\-*/&]', lambda x, t: (_Parser.LEX_OP, t)),
            (r'-?[\d\.]+', lambda x, t: (_Parser.LEX_CONST, t)),
            (r'\$\$?#?\w+', lambda x, t: (_Parser.LEX_ID, t)),
            (r'\$', lambda x, t: (_Parser.LEX_ID, t)),
            (r'\w+', lambda x, t: (_Parser.LEX_ID, t)),
            (r'".*?(?:(?<!\\)")', lambda x, t: (_Parser.LEX_CONST, t[1:-1])),
            (r'\'.*?(?:(?<!\\)\')', lambda x, t: (_Parser.LEX_CONST, t[1:-1])),
            (r'\n[ \t]*#.*?(?:(?=\n)|$)', lambda x, t: _Parser.LEX_NEWLINE),
            (r'\s', lambda x, t: _Parser.LEX_NEWLINE if t == '\n' else None),
        ],
        flags=re.DOTALL,
    )


# Limit on the widths and number precisions in template format specifications,
# to prevent templates from using up all memory
MAX_FORMAT_WIDTH = 1000
# Limit on the length of the formats used by the format_number() template function,
# which can contain arbitrary text around the number
MAX_NUMBER_TEMPLATE_LENGTH = 2000
# [[fill]align][sign][z][#][0][width][grouping][.precision]
format_spec_pat = re.compile(r'(?:.?[<>=^])?[-+ ]?z?#?(\d*)[,_]?(?:\.(\d+))?', re.DOTALL)


def check_format_spec(spec: str, is_string: bool) -> None:
    mo = format_spec_pat.match(spec)
    assert mo is not None  # every part of the pattern is optional
    width, precision = mo.groups()
    # A precision only truncates strings, so is harmless for them
    too_large = int(width or 0) > MAX_FORMAT_WIDTH or (not is_string and int(precision or 0) > MAX_FORMAT_WIDTH)
    # Braces would create new replacement fields, which can access attributes
    if too_large or '{' in spec or '}' in spec:
        raise ValueError(_('Invalid format specification: {0}').format(spec))


class TemplateFormatter(string.Formatter):
    """
    Provides a format function that substitutes '' for any missing value
    """

    _validation_string = 'This Is Some Text THAT SHOULD be LONG Enough.%^&*'

    # Dict to do recursion detection. It is up to the individual get_value
    # method to use it. It is cleared when starting to format a template
    composite_values = {}

    def __init__(self) -> None:
        string.Formatter.__init__(self)
        self.book: Metadata | None = None
        self.kwargs: Kwargs | None = None
        self.strip_results = True
        self.column_name: str | None = None
        self.template_cache: TemplateCache | None = None
        self.global_vars: dict[str, str] = {}
        self.locals: Locals = {}
        self.funcs: Funcs = formatter_functions().get_functions()
        self._interpreters: list[_Interpreter] = []
        self._template_parser: _Parser | None = None
        self.recursion_stack = []
        self.recursion_level = -1
        self._caller: FormatterFuncsCaller | None = None
        self.python_context_object: PythonTemplateContext | None = None
        self.database: Cache | LibraryDatabase | None = None
        self.allow_python_templates: bool | None = None

    def _do_format(self, val: str, fmt: str) -> str:
        if not fmt or not val:
            return val
        if val == self._validation_string:
            val = '0'
        typ = fmt[-1]
        fval: str | int | float = val
        if typ == 's':
            pass
        elif 'bcdoxXn'.find(typ) >= 0:
            try:
                fval = int(val)
            except Exception:
                raise ValueError(_('format: type {0} requires an integer value, got {1}').format(typ, val))
        elif 'eEfFgGn%'.find(typ) >= 0:
            try:
                fval = float(val)
            except Exception:
                raise ValueError(_('format: type {0} requires a decimal (float) value, got {1}').format(typ, val))
        check_format_spec(fmt, isinstance(fval, str))
        return str(('{0:' + fmt + '}').format(fval))

    def _explode_format_string(self, fmt: str) -> tuple[str, ...]:
        try:
            matches = self.format_string_re.match(fmt)
            if matches is None or matches.lastindex != 3:
                return fmt, '', ''
            return matches.groups()
        except Exception:
            if DEBUG:
                traceback.print_exc()
            return fmt, '', ''

    format_string_re = re.compile(r'^(.*)\|([^\|]*)\|(.*)$', re.DOTALL)
    compress_spaces = re.compile(r'\s+')
    backslash_comma_to_comma = re.compile(r'\\,')

    @property
    def arg_parser(self) -> re.Scanner:  # type: ignore
        return args_scanner()

    # ################# Template language lexical analyzer ######################

    @property
    def lex_scanner(self) -> re.Scanner:  # type: ignore
        return cached_lex_scanner()

    def _eval_program(self, val: str | None, prog: str, column_name: str | None, global_vars: dict[str, str], break_reporter: BreakReporter | None) -> str:
        if column_name is not None and self.template_cache is not None:
            tree = self.template_cache.get(column_name, None)
            if not tree:
                tree = self.gpm_parser.program(self, self.funcs, self.lex_scanner.scan(prog))
                self.template_cache[column_name] = tree
        else:
            tree = self.gpm_parser.program(self, self.funcs, self.lex_scanner.scan(prog))
        return self.gpm_interpreter.program(self.funcs, self, tree, val, global_vars=global_vars, break_reporter=break_reporter)  # ty: ignore[invalid-argument-type]

    def _eval_sfm_call(self, template_name: str, args: Sequence[str], global_vars: dict[str, str]) -> str | None:
        # Callers only pass names of stored templates, which are FormatterUserFunction instances
        func = cast('FormatterUserFunction', self.funcs[template_name])
        compiled_text = func.cached_compiled_text
        if func.object_type is StoredObjectType.StoredGPMTemplate:
            if compiled_text is None:
                compiled_text = self.gpm_parser.program(self, self.funcs, self.lex_scanner.scan(func.program_text[len('program:') :]))
                func.cached_compiled_text = compiled_text
            return self.gpm_interpreter.program(self.funcs, self, func, None, is_call=True, args=args, global_vars=global_vars)
        elif function_object_type(func) is StoredObjectType.StoredPythonTemplate:
            if compiled_text is None:
                compiled_text = self.compile_python_template(func.program_text[len('python:') :])
                func.cached_compiled_text = compiled_text
            return self._run_python_template(compiled_text, args)

    def _eval_python_template(self, template: str, column_name: str | None) -> str:
        if column_name is not None and self.template_cache is not None:
            func = self.template_cache.get(column_name + '::python', None)
            if not func:
                func = self.compile_python_template(template)
                self.template_cache[column_name + '::python'] = func
        else:
            func = self.compile_python_template(template)
        return self._run_python_template(func, arguments=None)  # ty: ignore[invalid-argument-type]

    def _run_python_template(self, compiled_template: PythonTemplate, arguments: Sequence[str] | None) -> str:
        try:
            db = get_database(self.book, None)
            db = db if db is not None else self.database
            assert self.python_context_object is not None
            self.python_context_object.set_values(db=db, globals=self.global_vars, arguments=arguments, formatter=self, funcs=self._caller)
            rslt = compiled_template(self.book, self.python_context_object)
        except StopException:
            raise
        except Exception as e:
            stack = traceback.extract_tb(sys.exc_info()[2])
            ss = stack[-1]
            if getattr(e, 'is_internal', False):
                # Exception raised by FormatterFuncsCaller
                # get the line inside the current template instead of the FormatterFuncsCaller
                for s in reversed(stack):
                    if s.filename == '<string>':
                        ss = s
                        break

            raise ValueError(_('Error in function {0} on line {1} : {2} - {3}').format(ss.name, ss.lineno, type(e).__name__, str(e)))
        if not isinstance(rslt, str):
            raise ValueError(_('The Python template returned a non-string value: {!r}').format(rslt))  # ruff: ignore[type-check-without-type-error]
        return rslt

    def compile_python_template(self, template: str) -> PythonTemplate:
        if self.allow_python_templates is None:
            if os.environ.get('CALIBRE_ALLOW_PYTHON_TEMPLATES', '1') != '1':
                raise ValueError(_('Python templates disallowed by the {} environment variable').format('CALIBRE_ALLOW_PYTHON_TEMPLATES'))
        elif not self.allow_python_templates:
            raise ValueError(_('Python templates disallowed by policy for this formatter'))

        def replace_func(mo: re.Match[str]) -> str:
            return mo.group().replace('\t', '    ')

        prog = '\n'.join([re.sub(r'^\t*', replace_func, line) for line in template.splitlines()])
        locals_ = {}
        if DEBUG and tweaks.get('enable_template_debug_printing', False):
            print(prog)
        try:
            exec(prog, locals_)
            func = locals_['evaluate']
            return func
        except SyntaxError as e:
            raise ValueError(_('Syntax error on line {0} column {1}: text {2}').format(e.lineno, e.offset, e.text))
        except KeyError:
            raise ValueError(_('The {0} function is not defined in the template').format('evaluate'))

    # ################# Override parent classes methods #####################

    def get_value(self, key: int | str, args: Sequence[object], kwargs: Kwargs) -> str:
        raise Exception('get_value must be implemented in the subclass')

    def format_field(self, value: str, format_spec: str) -> str:
        # ensure we are dealing with a string.
        if isinstance(value, numbers.Number):
            if value:
                value = str(value)
            else:
                value = ''
        # Handle conditional text
        format_spec, prefix, suffix = self._explode_format_string(format_spec)

        # Handle functions
        # First see if we have a functional-style expression
        if format_spec.startswith("'"):
            p = 0
        else:
            p = format_spec.find(":'")
            if p >= 0:
                p += 1
        if p >= 0 and format_spec[-1] == "'":
            value = self._eval_program(value, format_spec[p + 1 : -1], None, self.global_vars, None)
            colon = format_spec[0:p].find(':')
            if colon < 0:
                dispfmt = ''
            else:
                dispfmt = format_spec[0:colon]
        else:
            # check for old-style function references
            p = format_spec.find('(')
            dispfmt = format_spec
            if p >= 0 and format_spec[-1] == ')':
                colon = format_spec[0:p].find(':')
                if colon < 0:
                    dispfmt = ''
                    colon = 0
                else:
                    dispfmt = format_spec[0:colon]
                    colon += 1

                fname = format_spec[colon:p].strip()
                if fname in self.funcs:
                    func = self.funcs[fname]
                    if func.arg_count == 2:
                        # only one arg expected. Don't bother to scan. Avoids need
                        # for escaping characters
                        args = [format_spec[p + 1 : -1]]
                    else:
                        args = self.arg_parser.scan(format_spec[p + 1 :])[0]
                        args = [self.backslash_comma_to_comma.sub(',', a) for a in args]
                    if func.object_type is not StoredObjectType.PythonFunction:
                        args.insert(0, value)
                        value = self._eval_sfm_call(fname, args, self.global_vars)  # ty: ignore[invalid-assignment]
                    else:
                        if (func.arg_count == 1 and (len(args) != 1 or args[0])) or (func.arg_count > 1 and func.arg_count != len(args) + 1):
                            raise ValueError(_('Incorrect number of arguments for function {0}').format(fname))
                        if func.arg_count == 1:
                            value = func.eval_(self, self.kwargs, self.book, self.locals, value)  # ty: ignore[invalid-assignment]
                            if self.strip_results:
                                value = value.strip()
                        else:
                            value = func.eval_(self, self.kwargs, self.book, self.locals, value, *args)  # ty: ignore[invalid-assignment]
                            if self.strip_results:
                                value = value.strip()
                else:
                    return _('%s: unknown function') % fname
        if value:
            value = self._do_format(value, dispfmt)
        if not value:
            return ''
        return prefix + value + suffix

    def evaluate(
        self, format_spec: str, args: Sequence[object], kwargs: Kwargs, global_vars: dict[str, str], break_reporter: BreakReporter | None = None
    ) -> str:
        if format_spec.startswith('program:'):
            ans = self._eval_program(kwargs.get('$', None), format_spec[8:], self.column_name, global_vars, break_reporter)  # ty: ignore[invalid-argument-type]
        elif format_spec.startswith('python:'):
            ans = self._eval_python_template(format_spec[7:], self.column_name)
        else:
            ans = self.vformat(format_spec, args, kwargs)  # ty: ignore[no-matching-overload]
            if self.strip_results:
                ans = self.compress_spaces.sub(' ', ans)
        if self.strip_results:
            ans = ans.strip(' ')
        return ans

    # It is possible for a template to indirectly invoke other templates by
    # doing field references of composite columns. If this happens then the
    # reference can use different parameters when calling safe_format(). Because
    # the parameters are saved as instance variables they can possibly affect
    # the 'calling' template. To avoid this problem, save the current formatter
    # state when recursion is detected. Save state at level zero to be sure that
    # all class instance variables are restored to their base settings.

    def save_state(self) -> FormatterState:
        self.recursion_level += 1
        return (
            self.strip_results,
            self.column_name,
            self.template_cache,
            self.kwargs,
            self.book,
            self.global_vars,
            self.funcs,
            self.locals,
            self._caller,
            self.python_context_object,
            self.database,
        )

    def restore_state(self, state: FormatterState | None) -> None:
        self.recursion_level -= 1
        if state is None:
            raise ValueError(_('Formatter state restored before saved'))
        (
            self.strip_results,
            self.column_name,
            self.template_cache,
            self.kwargs,
            self.book,
            self.global_vars,
            self.funcs,
            self.locals,
            self._caller,
            self.python_context_object,
            self.database,
        ) = state

    # Allocate an interpreter if the formatter encounters a GPM or TPM template.
    # We need to allocate additional interpreters if there is composite recursion
    # so that the templates are evaluated by separate instances. It is OK to
    # reuse already-allocated interpreters because their state is initialized on
    # call. As a side effect, no interpreter is instantiated if no TPM/GPM
    # template is encountered.

    @property
    def gpm_interpreter(self) -> _Interpreter:
        while len(self._interpreters) <= self.recursion_level:
            self._interpreters.append(_Interpreter())
        return self._interpreters[self.recursion_level]

    # Allocate a parser if needed. Parsers cannot recurse so one is sufficient.

    @property
    def gpm_parser(self) -> _Parser:
        if self._template_parser is None:
            self._template_parser = _Parser()
        return self._template_parser

    # ######### a formatter that throws exceptions ############

    def unsafe_format(
        self,
        format_spec: str,
        kwargs: Kwargs,
        book: Book,
        strip_results: bool = True,
        global_vars: dict[str, str] | None = None,
        python_context_object: PythonTemplateContext | None = None,
    ) -> str:
        state = self.save_state()
        try:
            self._caller = FormatterFuncsCaller(self)
            self.strip_results = strip_results
            self.column_name = self.template_cache = None
            self.kwargs = kwargs
            self.book = book  # ty: ignore[invalid-assignment]
            self.composite_values = {}
            self.locals = {}
            self.global_vars = global_vars if isinstance(global_vars, dict) else {}
            if isinstance(python_context_object, PythonTemplateContext):
                self.python_context_object = python_context_object
            else:
                self.python_context_object = PythonTemplateContext()
            return self.evaluate(format_spec, [], kwargs, self.global_vars)
        finally:
            self.restore_state(state)

    # ######### a formatter guaranteed not to throw an exception ############

    def safe_format(
        self,
        format_spec: str,
        kwargs: Kwargs,
        error_value: str,
        book: Book,
        column_name: str | None = None,
        template_cache: TemplateCache | None = None,
        strip_results: bool = True,
        template_functions: Funcs | None = None,
        global_vars: dict[str, str] | None = None,
        break_reporter: BreakReporter | None = None,
        python_context_object: PythonTemplateContext | None = None,
        database: Cache | LibraryDatabase | None = None,
    ) -> str:
        state = self.save_state()
        if self.recursion_level == 0:
            # Initialize the composite values dict and database if this is the
            # base-level call. Recursive calls will use the same dict.
            self.composite_values = {}
            self.database = database
        try:
            self._caller = FormatterFuncsCaller(self)
            self.strip_results = strip_results
            self.column_name = column_name
            self.template_cache = template_cache
            self.kwargs = kwargs
            self.book = book  # ty: ignore[invalid-assignment]
            self.global_vars = global_vars if isinstance(global_vars, dict) else {}
            if isinstance(python_context_object, PythonTemplateContext):
                self.python_context_object = python_context_object
            else:
                self.python_context_object = PythonTemplateContext()
            if template_functions:
                self.funcs = template_functions
            else:
                self.funcs = formatter_functions().get_functions()
            self.locals = {}
            try:
                ans = self.evaluate(format_spec, [], kwargs, self.global_vars, break_reporter=break_reporter)
            except StopException as e:
                ans = error_message(e)
            except Exception as e:
                template_error_reporter(e, format_spec, kwargs, book, column_name)
                ans = error_value + ' ' + error_message(e)
            return ans
        finally:
            self.restore_state(state)


class ValidateFormatter:
    """
    Provides a formatter that uses a fake book. This class must be used only
    in the GUI thread.

    It is a class instead of a function for compatibility reasons.
    """

    def validate(self, template: str) -> str:
        from calibre.gui2 import is_gui_thread

        if not is_gui_thread():
            raise ValueError('A ValidateFormatter must only be used in the GUI thread')

        from calibre.ebooks.metadata.book.base import get_model_metadata_instance
        from calibre.ebooks.metadata.book.formatter import SafeFormat

        return SafeFormat().unsafe_format(template, {}, get_model_metadata_instance())


validation_formatter = ValidateFormatter()


class EvalFormatter(TemplateFormatter):
    """
    A template formatter that uses a simple dict instead of an mi instance
    """

    def get_value(self, key: int | str, args: Sequence[object], kwargs: Kwargs) -> str:
        if key == '':
            return ''
        name = str(key)
        # Use the exact name if present, falling back to a case insensitive
        # lookup for compatibility
        key = name if name in kwargs else name.lower()
        return kwargs.get(key, _('No such variable {0}').format(name))  # ty: ignore[invalid-explicit-return]


# DEPRECATED. This is not thread safe. Do not use.
eval_formatter = EvalFormatter()
