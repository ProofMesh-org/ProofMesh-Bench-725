import Lean.Elab.Frontend
import Lean.Meta.Reduce
import Lean.Meta.Transform
import Lean.Replay
import Lean.Util.CollectAxioms

open Lean in
private def expandLocalHelpers (base env : Environment) (dep : Name) (proof : Expr) : CoreM Expr := do
  -- Ordinary reduction leaves theorem applications opaque. Expose submitted
  -- bodies recursively, retaining the candidate itself as the reference to test.
  let expanded ← Core.transform proof (pre := fun e => do
    let .const name levels := e | return .continue
    if name == dep || base.contains name then return .done e
    let some info := env.toKernelEnv.find? name | throwError "unresolved local constant"
    unless info.hasValue (allowOpaque := true) do return .done e
    return .visit (← Core.instantiateValueLevelParams info levels (allowOpaque := true)))
  Core.betaReduce expanded

/- The driver passes four quoted strings to this already elaborated command.
   Elaborate the worker and the registered target in isolation.
   Nothing after the worker code is parsed with the worker's notation. -/
open Lean in
def m4Inspect (source decl statement dependency : String) : Elab.Command.CommandElabM Unit := do
  let base ← getEnv
  let ctx := Parser.mkInputContext source "<submitted>"
  -- audit_source first compiles the exact, unmodified file with its own imports.
  -- This second inspection has only the fixed imports above.
  let (_, parser, msgs) ← Parser.parseHeader ctx
  let st ← Elab.IO.processCommands ctx parser (Elab.Command.mkState base msgs {})
  if st.commandState.messages.hasErrors then throwError "elaboration failed"
  let env := st.commandState.env
  let names := env.constants.foldStage2 (fun ns n _ => if base.contains n then ns else ns.push n) (#[] : Array Name)
  withEnv env do
    let mut used := #[]
    for n in names do
      let axs ← collectAxioms n
      unless axs.all (fun a => [``propext, ``Classical.choice, ``Quot.sound].contains a) do
        throwError "nonstandard axioms"
      for a in axs do
        unless used.contains a do used := used.push a
    let mut result := [("declaration_count", toJson names.size), ("axioms", toJson (used.map toString))]
    unless decl.isEmpty do
      let name := Name.mkSimple decl
      unless names.contains name do throwError "missing declaration"
      let some (.thmInfo thm) := env.toKernelEnv.find? name | throwError "expected theorem"
      -- Both elaborations start from base. Only the comparison kernel sees
      -- the union. Recheck the target and every generated auxiliary there.
      let (frozen, messages) ← Elab.process ("def m4FrozenTarget : Prop := (" ++ statement ++ ")") base {}
      if messages.hasErrors then throwError "invalid frozen proposition"
      let some (.defnInfo target) := frozen.toKernelEnv.find? `m4FrozenTarget | throwError "missing target"
      let additions := frozen.constants.foldStage2 (fun cs n ci =>
        if base.contains n then cs else cs.insert n ci) ({} : Std.HashMap Name ConstantInfo)
      for (n, ci) in additions do
        if (env.toKernelEnv.find? n).isSome || ci.isUnsafe || ci.isPartial then
          throwError "conflicting or unsupported target declaration: {n}"
      let combined := Environment.ofKernelEnv (← env.toKernelEnv.replay additions)
      unless Kernel.isDefEqGuarded combined {} thm.type target.value do throwError "wrong target"
      unless dependency.isEmpty do
        let dep := Name.mkSimple dependency
        let some (.thmInfo helper) := env.toKernelEnv.find? dep | throwError "missing upstream"
        -- Zeta eliminates unused have/let bindings, then reduce beta and iota redexes.
        -- And.left/right are opaque theorems, so eliminate the projection of
        -- an explicit constructor too. The kernel rechecks the resulting term.
        let proof ← Elab.Command.liftTermElabM do
          let expanded ← expandLocalHelpers base env dep thm.value
          let body ← Meta.reduceAll (← Meta.zetaReduce expanded)
          let body ← Core.transform body (post := fun e => do
            if e.isAppOfArity ``And.left 3 || e.isAppOfArity ``And.right 3 then
              let pair := e.appArg!.consumeMData
              if pair.isAppOfArity ``And.intro 4 then
                return .done (if e.isAppOf ``And.left then pair.appFn!.appArg! else pair.appArg!)
            return .done e)
          Meta.reduceAll body
        let .ok ty := Kernel.check env {} proof | throwError "invalid reduced proof"
        unless Kernel.isDefEqGuarded combined {} ty target.value do throwError "reduction changed target"
        let .ok same := Kernel.isDefEq combined {} helper.type target.value | throwError "type check failed"
        -- Use Lean's original UTF-8 byte positions to replace just the upstream
        -- proof. Require an unambiguous simple theorem declaration in its prefix.
        let mut ranges := #[]
        let mut declarations := #[]
        let mut consumers := #[]
        for cmd in st.commands do
          if cmd.isOfKind ``Parser.Command.declaration then
            let d := cmd[1]
            if d.isOfKind ``Parser.Command.theorem && d[3].isOfKind ``Parser.Command.declValSimple then
              let some span := d[3].getRange? | throwError "missing theorem body span"
              if d[1][0].getId == dep then
                let some full := cmd.getRange? | throwError "missing dependency span"
                declarations := declarations.push #[full.start.byteIdx, full.stop.byteIdx]
                ranges := ranges.push #[span.start.byteIdx, span.stop.byteIdx]
              if d[1][0].getId == name then
                consumers := consumers.push #[span.start.byteIdx, span.stop.byteIdx]
        result := [("direct", toJson (thm.value.getUsedConstants.contains dep)),
          ("live", toJson (proof.getUsedConstants.contains dep)),
          ("distinct", toJson (!same)),
          ("declarations", toJson declarations), ("consumers", toJson consumers),
          ("ranges", toJson ranges)] ++ result
    IO.println ("M4CHECK " ++ (Json.mkObj result).compress)
