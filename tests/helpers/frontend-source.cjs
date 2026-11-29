/** Extract actual top-level JavaScript nodes without depending on code formatting. */
const assert = require('node:assert/strict');
const acorn = require('acorn');
const parsed = new Map();

function nodes(source) {
  if (!parsed.has(source)) {
    parsed.set(source, acorn.parse(source, { ecmaVersion: 'latest', sourceType: 'script' }).body);
  }
  return parsed.get(source);
}

function matches(node, source, marker) {
  const name = marker.trim().match(/^(?:async\s+)?function\s+(\w+)/)?.[1];
  if (name) return node.type === 'FunctionDeclaration' && node.id.name === name;
  const variable = marker.trim().match(/^(?:let|const|var)\s+(\w+)/)?.[1];
  if (variable)
    return (
      node.type === 'VariableDeclaration' && node.declarations.some((d) => d.id.name === variable)
    );
  const assignment = node.type === 'ExpressionStatement' ? node.expression : null;
  const handler = marker.match(/^\$\('([^']+)'\)\.(\w+)/);
  if (handler && assignment?.type === 'AssignmentExpression') {
    const left = assignment.left;
    return (
      left.type === 'MemberExpression' &&
      left.property.name === handler[2] &&
      left.object.type === 'CallExpression' &&
      left.object.callee.name === '$' &&
      left.object.arguments[0]?.value === handler[1]
    );
  }
  if (marker.startsWith('window.openApifyReview')) {
    return (
      assignment?.type === 'AssignmentExpression' &&
      assignment.left.object?.name === 'window' &&
      assignment.left.property?.name === 'openApifyReview'
    );
  }
  if (marker.startsWith("if(currentView==='scan'")) return node.type === 'IfStatement';
  if (marker.startsWith('document.addEventListener') && marker.includes('dataset.proposalReview')) {
    return (
      assignment?.type === 'CallExpression' &&
      assignment.callee.object?.name === 'document' &&
      source.slice(node.start, node.end).includes('dataset.proposalReview')
    );
  }
  return source.slice(node.start, node.end).startsWith(marker);
}

function sourceIndex(source, marker, from = 0) {
  const node = nodes(source).find((n) => n.start >= from && matches(n, source, marker));
  assert.ok(node, `Source node not found: ${marker}`);
  return node.start;
}

function statementSource(source, marker) {
  const node = nodes(source).find((n) => matches(n, source, marker));
  assert.ok(node, `Source statement not found: ${marker}`);
  return source.slice(node.start, node.end);
}

module.exports = { sourceIndex, statementSource };
