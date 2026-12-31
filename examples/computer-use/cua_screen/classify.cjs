// Parse only. No evaluation, network access, or persisted bindings.
const {parse} = require('acorn');
const {history, code} = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const handles = new Map();
const property = node => node.computed ? node.property.value : node.property.name;
const id = node => node?.type === 'Identifier' ? node.name : undefined;
const member = node => node?.type === 'MemberExpression';

const unchain = node => node?.type === 'ChainExpression' ? node.expression : node;

// Pure observations of an initialized binding. Avoid evaluating user code
// or assuming that property access, coercion, or other identifiers are safe.
function pureRead(expr, name) {
  const pure = child => pureRead(child, name);
  switch (expr.type) {
    case 'Identifier': return expr.name === name;
    case 'Literal':
    case 'ThisExpression':
    case 'FunctionExpression':
    case 'ArrowFunctionExpression': return true;
    case 'UnaryExpression':
      return ['typeof', 'void', '!'].includes(expr.operator) && pure(expr.argument);
    case 'LogicalExpression': return pure(expr.left) && pure(expr.right);
    case 'BinaryExpression':
      return ['===', '!=='].includes(expr.operator) && pure(expr.left) && pure(expr.right);
    case 'ConditionalExpression':
      return pure(expr.test) && pure(expr.consequent) && pure(expr.alternate);
    case 'SequenceExpression': return expr.expressions.every(pure);
    case 'ArrayExpression': return expr.elements.every(item => !item || pure(item));
    case 'ObjectExpression':
      return expr.properties.every(prop => prop.type === 'Property' && !prop.computed && pure(prop.value));
    case 'TemplateLiteral': return expr.expressions.length === 0;
    default: return false;
  }
}

function inspect(source, success) {
  const tree = parse(source, {ecmaVersion: 'latest', sourceType: 'module', allowAwaitOutsideFunction: true});
  // Evaluate declarators in source order, whether separated by commas or statements.
  const steps = tree.body.flatMap(stmt =>
    stmt.type === 'VariableDeclaration' ? stmt.declarations : [stmt]);
  // Only the outcome of the entire snippet is recorded. Pure reads of
  // the just-assigned identifier cannot have caused a later failure.
  // If a subsequent action could have thrown, preserve the possibility of
  // native access until a successful rebind or reset resolves it.
  function mayFailLater(name, node) {
    return steps.some(stmt => {
      if (stmt.start < node.end || stmt.type === 'EmptyStatement') return false;
      if (stmt.type === 'ExpressionStatement') return !pureRead(stmt.expression, name);
      if (stmt.type === 'VariableDeclarator') {
        return !id(stmt.id) || (stmt.init && !pureRead(stmt.init, name));
      }
      return stmt.type !== 'FunctionDeclaration';
    });
  }
  let usesApp = false;
  // Only direct top-level assignments establish persistent REPL bindings.
  function visit(node, top = false) {
    if (!node?.type) return;
    if (top && node.type === 'ExpressionStatement') return visit(node.expression, true);
    if (top && (node.type === 'VariableDeclarator' ||
                (node.type === 'AssignmentExpression' && node.operator === '='))) {
      const target = node.id || node.left;
      const value = node.init || node.right;
      visit(target);
      visit(value); // Evaluate the RHS while the prior binding still applies.
      const name = id(target);
      const rhs = unchain(value?.type === 'AwaitExpression' ? value.argument : value);
      const callee = rhs?.type === 'CallExpression' ? unchain(rhs.callee) : undefined;
      if (name && member(callee) && id(callee.object) === 'cua') {
        const method = property(callee);
        if (method === 'getApp') {
          if (success) handles.set(name, 'app');
          else if (mayFailLater(name, node)) handles.set(name, 'possible-app');
        } else if (success && ['getTab', 'createBrowserTab', 'getBrowser'].includes(method)) {
          handles.set(name, 'browser');
        }
      }
      return;
    }
    if (member(node)) {
      const receiver = id(node.object);
      const kind = handles.get(receiver);
      if (kind === 'app' || kind === 'possible-app' || (receiver === 'cua' && property(node) === 'getApp')) usesApp = true;
      if (member(node.object) && id(node.object.object) === 'cua' &&
          property(node.object) === 'computer' && property(node) === 'launch_app') usesApp = true;
    }
    for (const child of Object.values(node)) {
      if (Array.isArray(child)) child.forEach(item => visit(item));
      else if (child?.type) visit(child);
    }
  }
  for (const step of steps) visit(step, true);
  return usesApp;
}
for (const [body, success] of history) {
  try { inspect(body, success); } catch (e) {
    if (!(e instanceof SyntaxError)) throw e;
  }
}
process.stdout.write(inspect(code, true) ? 'native' : 'other');
