import { test } from "node:test";
import assert from "node:assert/strict";
import { answerParts, connectionSteps, supportSummary } from "../src/answer.ts";

const citations = ["x", "y"].map(id => ({citation_id: id}));
const parts = (...sentences) => answerParts({citations, sentences});
const said = (support, ids = ["x"]) => ({text: "Text.", support, citation_ids: ids});

test("citations become their number in the source list; unknown ones are dropped", () => {
  assert.deepEqual(parts(said("supported", ["y", "missing", "x"]))[0].sources, [2, 1]);
  assert.deepEqual(answerParts({citations: []}), []);
});

test("only an explicit verdict is shown as one", () => {
  for (const value of ["unchecked", "", undefined, "SUPPORTED", "maybe"])
    assert.equal(parts(said(value))[0].support, "unchecked");
  assert.equal(parts(said("supported"))[0].support, "supported");
  assert.equal(parts(said("unsupported"))[0].support, "unsupported");
});

test("the summary warns unless every sentence is supported", () => {
  assert.deepEqual(supportSummary(parts(said("supported"), said("supported"))),
    {text: "All 2 sentences are backed by their sources.", warning: false});
  assert.equal(supportSummary(parts(said("supported"))).warning, false);
  assert.deepEqual(supportSummary(parts(said("supported"), said("unsupported"), said("unchecked"))),
    {text: "1 sentence backed by sources · 1 not backed by the cited sources · 1 not checked.", warning: true});
  assert.deepEqual(supportSummary(parts(said("unchecked"))), {text: "1 sentence not checked.", warning: true});
});

test("a source found through connections says which facts led to it", () => {
  const step = {subject: "Ravi", relation: "works on", object: "Payments", display_name: "people.txt"};
  assert.deepEqual(connectionSteps({citation_id: "x", connections: [step]}), ["Ravi works on Payments (people.txt)"]);
  assert.deepEqual(connectionSteps({citation_id: "x"}), []);
});
