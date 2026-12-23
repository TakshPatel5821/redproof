"""Checks with real toolchains. Each is skipped where its language is not installed."""
import os
import re
import shutil
import subprocess

import pytest

from redproof.changes import has_inline_tests
from redproof.report import markdown, plain
from redproof.scan import _go_nothing, apply, scan


def codes(probes):
    return [p.code for p in probes]


def need(tool, version=None):
    skip = pytest.fail if os.environ.get("ALL_LANGUAGES") else pytest.skip
    if not shutil.which(tool):
        skip(f"{tool} is not installed")
    if version:
        found = subprocess.run([tool, "--version"], capture_output=True, text=True).stdout
        if tuple(map(int, re.findall(r"\d+", found)[:2])) < version:
            skip(f"{tool} is too old")


JS_TEST = "import test from 'node:test';\nimport assert from 'node:assert';\nimport * as shop from '../shop.js';\n"
JS_NEW = """
export function refund(n) {
  return -n;
}
export function fee(n) {
  if (n > 10 && n !== 13) {
    return 0;
  }
  return 1;
}
"""


def test_javascript_new_file_with_one_function_tested(repo):
    need("node")
    repo.commit(package_dot_json='{"type": "module"}')
    repo.commit(shop_dot_js="export function add(a, b) {\n  return a + b;\n}" + JS_NEW,
                test__shop_dot_test_dot_js=JS_TEST + "test('add', () => assert.equal(shop.add(1, 2), 3));\n")
    report = repo.check("node --test")
    assert report.verdict == "partly"
    # One line per function, not one per statement inside it.
    assert codes(report.unnoticed) == ["export function refund(n) {", "export function fee(n) {"]
    assert codes(report.noticed) == ["export function add(a, b) {"]


def test_javascript_function_that_runs_but_is_never_checked(repo):
    need("node")
    repo.commit(package_dot_json='{"type": "module"}', shop_dot_js="export const add = (a, b) => a + b;\n",
                test__shop_dot_test_dot_js=JS_TEST + "test('add', () => assert.equal(shop.add(1, 2), 3));\n")
    repo.commit(shop_dot_js="export const add = (a, b) => a + b;\n" + JS_NEW, test__shop_dot_test_dot_js=JS_TEST + """
test('refund', () => { shop.refund(5); });
test('fee', () => { assert.equal(shop.fee(20), 0); assert.equal(shop.fee(1), 1); });
""")
    report = repo.check("node --test")
    assert report.verdict == "partly"
    assert codes(report.unnoticed) == ["export function refund(n) {", "(condition) n !== 13"]


def test_javascript_change_with_good_tests_is_proven(repo):
    need("node")
    repo.commit(package_dot_json='{"type": "module"}', README_dot_md="x")
    repo.commit(shop_dot_js="""// Prices.
import fs from 'node:fs';
export class Cart {
  items = [];
  add(price) {
    console.log('adding', price);
    if (!price) {
      throw new Error('no price');
    }
    this.items.push(price);
  }
  total() {
    let sum = 0
    for (const price of this.items) {
      sum += price
    }
    return sum
  }
}
""", test__shop_dot_test_dot_js=JS_TEST + """
test('cart', () => {
  const cart = new shop.Cart();
  cart.add(2); cart.add(3);
  assert.equal(cart.total(), 5);
  assert.throws(() => cart.add(0));
});
""")
    report = repo.check("node --test")
    assert report.verdict == "proven", plain(report)
    assert len(report.noticed) >= 8 and not report.unclear


def test_typescript(repo):
    need("node", (22, 18))
    repo.commit(package_dot_json='{"type": "module"}', README_dot_md="x")
    repo.commit(shop_dot_ts="""export interface Item { price: number; note?: string }
export type Rate = { value: number };
export function total(items: Item[], rate: { value: number } = { value: 1 }): number {
  const sum: number = items.reduce((a, i) => a + i.price, 0);
  return sum * rate.value;
}
export const label = (item: Item): string => `${item.note ?? 'none'} at ${item.price}`;
""", test__shop_dot_test_dot_ts="""import test from 'node:test';
import assert from 'node:assert';
import { total } from '../shop.ts';
test('total', () => assert.equal(total([{ price: 2 }]), 2));
""")
    report = repo.check("node --test")
    assert report.verdict == "partly"
    assert [c[:18] for c in codes(report.unnoticed)] == ["export const label"]  # and not the types


def test_go(repo):
    need("go")
    repo.commit(go_dot_mod="module shop\n\ngo 1.21\n", shop_dot_go="package shop\n")
    repo.commit(shop_dot_go="""package shop

import (
	"errors"
	"fmt"
)

const limit = 100

// Total adds up the prices.
func Total(prices []int) (int, error) {
	sum := 0
	for _, price := range prices {
		if price < 0 {
			return 0, errors.New("negative price")
		}
		sum += price
	}
	return min(sum, limit), nil
}

func Label(price int) string {
	return fmt.Sprintf("$%d", price)
}

func Tax(price float64) float64 {
	return price * 0.2
}
""", shop_test_dot_go="""package shop

import "testing"

func TestTotal(t *testing.T) {
	if got, _ := Total([]int{1, 2}); got != 3 {
		t.Fatal(got)
	}
	if _, err := Total([]int{-1}); err == nil {
		t.Fatal("no error")
	}
	Label(3)
}
""")
    report = repo.check("go test ./...")
    assert report.verdict == "partly", plain(report)
    # Label runs in a test, but nothing looks at the result.
    assert codes(report.unnoticed) == ["func Label(price int) string {", "func Tax(price float64) float64 {"]
    assert "sum += price" in codes(report.noticed)


RUST = """pub fn price(n: u32) -> u32 {
    n * 10
}
"""
RUST_TESTS = """
#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn one() {
        assert_eq!(price(1), 10);
    }
BULK}
"""
RUST_FIXED = """pub fn price(n: u32) -> u32 {
    if n >= 10 {
        return n * 9;
    }
    n * 10
}
"""
BULK = "    #[test]\n    fn bulk() {\n        assert_eq!(price(10), 90);\n    }\n"
CARGO = '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n'


def test_rust_tests_inside_the_changed_file(repo):
    need("cargo")
    repo.commit(Cargo_dot_toml=CARGO, _dot_gitignore="target\nCargo.lock\n", src__lib_dot_rs=RUST + RUST_TESTS.replace("BULK", ""))
    repo.commit(src__lib_dot_rs=RUST_FIXED + RUST_TESTS.replace("BULK", BULK))
    report = repo.check("cargo test --offline")
    assert report.verdict == "proven", plain(report)
    assert report.old_tests_on_new_code.passed
    # The same change without its test, and then with a function nobody calls.
    repo.commit(src__lib_dot_rs=RUST + RUST_TESTS.replace("BULK", ""))
    repo.commit(src__lib_dot_rs=RUST_FIXED + RUST_TESTS.replace("BULK", ""))
    assert repo.check("cargo test --offline").verdict == "unproven"
    repo.commit(src__lib_dot_rs="mod extra;\n" + RUST_FIXED + RUST_TESTS.replace("BULK", BULK), src__extra_dot_rs="""
#[derive(Debug)]
pub struct Tag { pub name: String }

pub fn double(n: u32) -> u32 {
    let twice: u32 = n * 2;
    twice
}

pub fn parse(text: &str) -> Result<u32, String> {
    text.parse::<u32>().map_err(|e| { e.to_string() })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn doubles() { assert_eq!(double(2), 4); }
}
""")
    report = repo.check("cargo test --offline")
    assert report.verdict == "partly", plain(report)
    assert codes(report.unnoticed) == ["pub fn parse(text: &str) -> Result<u32, String> {"]
    assert "pub fn double(n: u32) -> u32 {" in codes(report.noticed)


def test_a_language_without_finer_detail_is_never_called_proven_on_a_big_block(repo):
    """No Ruby needed: the point is what Redproof says when it cannot look inside."""
    repo.commit(run_dot_sh="grep -q 'def refund' shop.rb\n", README_dot_md="x")
    repo.commit(shop_dot_rb="def refund(n)\n  -n\nend\n\ndef tax(n)\n  n * 0.2\nend\n")
    report = repo.check("sh run.sh")
    assert report.verdict == "partly" and [p.big for p in report.unclear] == [True] and "piece by piece" in report.why
    assert "cannot tell which lines" in markdown(report) and "cannot tell which lines" in plain(report)


@pytest.mark.parametrize("path, code, quiet", [
    ("a.ts", "import {\n  a,\n  b,\n} from './x';\nexport interface P {\n  f(a: string): Promise<{ b: number }>;\n}\n", range(1, 8)),
    ("a.ts", "/* one\n   two */\nexport type A =\n  | 'x'\n  | 'y';\n", range(1, 6)),
    ("a.go", 'package a\n\nimport (\n\t"fmt"\n)\n\ntype T struct {\n\tn int\n}\n', [1, 3, 4, 5, 7, 8, 9]),
    ("a.rs", "use a::{b, c};\n#[derive(Debug)]\nstruct P<'a> {\n    n: &'a str,\n}\n", range(1, 6))])
def test_imports_types_and_comments_are_quiet(path, code, quiet):
    found = scan(path, code)
    assert found.quiet == set(quiet) and not found.pieces


@pytest.mark.parametrize("code", [
    "const a = `x ${b.map(c => `}{${c}`)} y`;\n", "const a = /[{'\"`]+\\/}/.test(b);\n", "const a = b.filter(c => /^x:\\/\\//.test(c));\n", "const a = b / 2; // it's {\n",
    "const a = '}' + \"{\\\"\" /* { */;\n"])
def test_brackets_in_strings_and_comments_do_not_confuse_the_scanner(code):
    found = scan("a.js", "function f(b) {\n" + code + "  return a;\n}\n")
    assert [p.line for p in found.pieces] == [1, 2, 3]


@pytest.mark.parametrize("line, shown", [
    ('for _, x := range []string{"a"} {', ["f()"]), ("if g([]T{x}) && y {", ["f()", "(condition) g([]T{x})", "(condition) y"]),
    ("if a, b := h(T{}), 1; a == b {", ["f()", "(condition) a == b"])])
def test_go_lists_are_not_mistaken_for_blocks(line, shown):
    code = f"package a\n\nfunc z() {{\n\tg()\n\t{line}\n\t\tf()\n\t}}\n}}\n"
    found = [p for p in scan("a.go", code).pieces if p.line in (5, 6)]
    assert sorted(p.label or code[p.start:p.end].strip() for p in found) == sorted(shown)


@pytest.mark.parametrize("signature, zero", [
    ("func (s *S) A(f func() error) (int, error)", ["*new(int)", "*new(error)"]), ("func A[P Q[P]](a P) (n int, err error)", ["*new(int)", "*new(error)"]),
    ("return func(yield func(e T) bool)", []), ("x(func(a int) error", ["*new(error)"]), ("func A() (a, b int)", None)])
def test_go_return_values(signature, zero):
    assert _go_nothing(signature) == zero


@pytest.mark.parametrize("line, shown", [
    ("if (!id) return Reply.json({ error: 'x' }, { status: 4 });", ["(condition) !id", "if (!id) return Reply.json({ error: 'x' }, { status: 4 });"]),
    ("for (const x of y) if (x)\n    go(x);", ["(condition) x", "for (const x of y) if (x)\n    go(x);"]),
    ("switch (id) { case 1: go(1); break; default: end(); }", ["break;", "end();", "go(1);"]),
    ("if (id) list.forEach((x) => { go(x); });", ["(condition) id", "go(x);"]), ("else { go(1); }", ["go(1);"])])
def test_javascript_branches_without_braces(line, shown):
    code = f"function z(id) {{\n  if (a)\n    b();\n  {line}\n}}\n"
    found = [p for p in scan("a.js", code).pieces if p.line == 4]
    assert sorted(p.label or code[p.start:p.end].strip() for p in found) == sorted(shown)


def test_code_without_a_final_line_break():
    assert [p.line for p in scan("a.js", "go(1);\nend(2)").pieces] == [1, 2]


def test_a_zero_is_not_replaced_by_the_same_zero():
    """Taking `return 0` back to the default value would change nothing, so the program stops there instead."""
    code = "fn f(n: u32) -> u32 {\n    go();\n    let z = 0;\n    if n > 1 { return n; }\n    return 0;\n}\n"
    same = [code[p.start:p.end].strip() for p in scan("a.rs", code).pieces if p.undone == p.crash]
    assert same == ["let z = 0;", "return 0;"]


def test_unbalanced_code_is_left_alone():
    assert scan("a.js", "function f( {") is None and scan("a.js", "}") is None and scan("a.rb", "x") is None


def test_every_undone_version_differs_from_the_original():
    code = "export function f(a: number): number {\n  if (a) {\n    return undefined;\n  }\n  let b = 0;\n  return a ? b : 1;\n}\n"
    found = scan("a.ts", code)
    undone = [apply(code, p.undone) for p in found.pieces]
    assert len(undone) == 5 and code not in undone
    assert all(text.count("\n") == code.count("\n") for text in undone)


def test_inline_tests_are_only_found_in_rust():
    assert has_inline_tests("a.rs", RUST + RUST_TESTS.replace("BULK", "")) and not has_inline_tests("a.rs", RUST)
    assert not has_inline_tests("a.js", "") and not has_inline_tests("a.rs", None)
