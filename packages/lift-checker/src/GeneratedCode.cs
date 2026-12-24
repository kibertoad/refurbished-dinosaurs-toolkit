namespace RefurbishedDinosaurs.LiftChecker;

using System.Globalization;
using System.Reflection;
using System.Runtime.Loader;
using System.Text;
using System.Text.RegularExpressions;

using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;
using Microsoft.CodeAnalysis.Emit;

using Spice86.Core.Emulator.ReverseEngineer.CfgCodeGeneration.Model;

/// <summary>One generated method that stands for a function of the original.</summary>
internal sealed record GeneratedFunction(string Method, ushort Segment, ushort Offset);

/// <summary>
/// The generator's C# for one executable, compiled for the check. It must be code at the generator's
/// Exact level (<c>--GeneratedCode +AsmExact</c>), whose registers, flags and memory equal the
/// original's after every instruction: at the default level the generator drops register and flag
/// values no observed caller reads, which this check would report as differences. Two changes are made
/// to it before compiling, and neither changes what it computes: each InterruptCall reports the
/// interrupt to the checker first, and a subclass overrides every generated function so that, except
/// for the function under check, it runs the original's code from the function's own address.
/// </summary>
internal sealed partial class GeneratedCode {
    private const string ClassName = "CfgGeneratedOverrides";
    private const string SubclassName = "LiftCheckedOverrides";

    [GeneratedRegex(@"^(?<name>.+)_(?<segment>[0-9A-F]{4})_(?<offset>[0-9A-F]{4})_(?<linear>[0-9A-F]{5})$")]
    private static partial Regex MethodName();

    /// <summary>The end of the name of the field that holds a method's delegate.</summary>
    [GeneratedRegex("Entry$")]
    private static partial Regex EntryField();

    /// <summary>What the generator's header comment says in code at its Exact level.</summary>
    private const string ExactLevel = "Fidelity: Exact";

    private GeneratedCode(Assembly assembly, IReadOnlyList<GeneratedFunction> functions,
        IReadOnlyDictionary<(ushort Segment, ushort Offset), IReadOnlySet<ushort>> redirectedReturns) {
        Assembly = assembly;
        Functions = functions;
        RedirectedReturns = redirectedReturns;
    }

    public Assembly Assembly { get; }
    public IReadOnlyList<GeneratedFunction> Functions { get; }

    /// <summary>
    /// The calls the record saw return elsewhere, as when a callee skips inline data after the call:
    /// the return address each call pushes, and the offsets in the same segment it returned to.
    /// </summary>
    public IReadOnlyDictionary<(ushort Segment, ushort Offset), IReadOnlySet<ushort>> RedirectedReturns { get; }

    public Type OverridesType => Assembly.GetType("Spice86.Generated." + SubclassName)!;

    public static GeneratedCode Compile(string directory) {
        List<SyntaxTree> trees = [];
        List<GeneratedFunction> functions = [];
        List<MethodDeclarationSyntax> methods = [];
        CSharpParseOptions parseOptions = CSharpParseOptions.Default.WithLanguageVersion(LanguageVersion.Preview);
        Dictionary<(ushort, ushort), IReadOnlySet<ushort>> redirectedReturns = [];
        bool exact = false;
        foreach (string file in Directory.GetFiles(directory, "*.cs").Order(StringComparer.Ordinal)) {
            if (Path.GetFileName(file) == "Program.cs") {
                continue;
            }
            string source = File.ReadAllText(file);
            exact |= source.Contains(ExactLevel, StringComparison.Ordinal);
            SyntaxTree tree = CSharpSyntaxTree.ParseText(source, parseOptions, file);
            SyntaxNode root = new InterruptRewriter().Visit(tree.GetRoot());
            trees.Add(CSharpSyntaxTree.Create((CSharpSyntaxNode)root, parseOptions, file));
            foreach (MethodDeclarationSyntax method in root.DescendantNodes().OfType<MethodDeclarationSyntax>()) {
                if (method.Parent is ClassDeclarationSyntax { Identifier.Text: ClassName }
                    && method.Modifiers.Any(SyntaxKind.VirtualKeyword)
                    && MethodName().IsMatch(method.Identifier.Text)) {
                    methods.Add(method);
                    AddRedirectedReturns(method, redirectedReturns);
                }
            }
        }
        if (!exact) {
            throw new InvalidDataException(
                $"{directory} has no '{ExactLevel}' header, so its registers and flags need not equal the original's: run record again, without a --GeneratedCode option in the config's spice86Arguments");
        }
        StringBuilder subclass = new();
        subclass.AppendLine(Preamble);
        foreach (MethodDeclarationSyntax method in methods) {
            Match match = MethodName().Match(method.Identifier.Text);
            string name = method.Identifier.Text;
            ushort segment = ushort.Parse(match.Groups["segment"].Value, NumberStyles.HexNumber, CultureInfo.InvariantCulture);
            ushort offset = ushort.Parse(match.Groups["offset"].Value, NumberStyles.HexNumber, CultureInfo.InvariantCulture);
            functions.Add(new GeneratedFunction(name, segment, offset));
            subclass.AppendLine(method.ParameterList.Parameters.Count == 0
                ? Override(name, segment, "", "", $"0x{offset:X4}")
                // A method with several entries takes the offset of the entry, or 0 for its first one.
                : Override(name, segment, "int loadOffset", "loadOffset", $"(ushort)(loadOffset == 0 ? 0x{offset:X4} : loadOffset)"));
        }
        subclass.AppendLine("}");
        trees.Add(CSharpSyntaxTree.ParseText(subclass.ToString(), parseOptions, "LiftCheckedOverrides.cs"));
        trees.Add(CSharpSyntaxTree.ParseText(HooksSource, parseOptions, "LiftHooks.cs"));

        CSharpCompilation compilation = CSharpCompilation.Create(
            "LiftChecker.Generated." + Guid.NewGuid().ToString("N"),
            trees,
            References(),
            new CSharpCompilationOptions(OutputKind.DynamicallyLinkedLibrary)
                .WithMetadataImportOptions(MetadataImportOptions.All)
                .WithNullableContextOptions(NullableContextOptions.Enable)
                .WithOverflowChecks(false)
                .WithOptimizationLevel(OptimizationLevel.Release));
        using MemoryStream image = new();
        EmitResult result = compilation.Emit(image);
        if (!result.Success) {
            string errors = string.Join(Environment.NewLine, result.Diagnostics
                .Where(diagnostic => diagnostic.Severity == DiagnosticSeverity.Error)
                .Take(20));
            throw new InvalidDataException("the generated code did not compile:" + Environment.NewLine + errors);
        }
        image.Position = 0;
        Assembly assembly = AssemblyLoadContext.Default.LoadFromStream(image);
        return new GeneratedCode(assembly, functions, redirectedReturns);
    }

    /// <summary>
    /// The methods of a function entered at an address, at instructions with these ids, in the ids' order.
    /// When the generator has several methods for one address, because two programs called different code there
    /// or because the code changed, each has the id of its first instruction in its name.
    /// </summary>
    public GeneratedFunction[] MethodsOf((ushort Segment, ushort Offset) address, int[] ids) {
        GeneratedFunction[] methods = [.. Functions.Where(function => (function.Segment, function.Offset) == address)];
        return methods.Length == 1
            ? methods
            : [.. ids.SelectMany(id => methods.Where(function =>
                MethodName().Match(function.Method).Groups["name"].Value.EndsWith($"_{id}", StringComparison.Ordinal)))];
    }

    /// <summary>The entry of a generated method, which takes the offset it is entered at when it has several.</summary>
    public static Func<int, Action> EntryOf(object overrides, GeneratedFunction function) {
        MethodInfo method = overrides.GetType().GetMethod(function.Method)!;
        if (method.GetParameters().Length == 0) {
            Func<Action> entry = method.CreateDelegate<Func<Action>>(overrides);
            return _ => entry();
        }
        return method.CreateDelegate<Func<int, Action>>(overrides);
    }

    /// <summary>
    /// The run addresses of the instructions the generator printed in each method, from the manifest beside
    /// the code.
    /// </summary>
    public static Dictionary<string, HashSet<uint>> PrintedInstructions(string directory) {
        string path = Path.Join(directory, GeneratedCodeManifest.FileName);
        if (!File.Exists(path)) {
            throw new FileNotFoundException($"{path} is missing: run record again");
        }
        Dictionary<string, HashSet<uint>> result = [];
        foreach (AddressMapEntryManifest entry in GeneratedCodeManifest.FromJson(File.ReadAllText(path)).AddressMap) {
            if (!result.TryGetValue(entry.Method, out HashSet<uint>? addresses)) {
                addresses = [];
                result[entry.Method] = addresses;
            }
            (ushort segment, ushort offset) = Inventory.ParseAddress(entry.Address);
            addresses.Add((uint)(segment * 16 + offset));
        }
        return result;
    }

    /// <summary>
    /// Reads the calls of a method that the generator printed as
    /// <c>NearCallReturnedElsewhere(cs1, 0x0053, ..., [new(cs1, 0x0055)])</c>, or the far or interrupt form.
    /// </summary>
    private static void AddRedirectedReturns(MethodDeclarationSyntax method, Dictionary<(ushort, ushort), IReadOnlySet<ushort>> redirectedReturns) {
        ushort segment = ushort.Parse(MethodName().Match(method.Identifier.Text).Groups["segment"].Value, NumberStyles.HexNumber, CultureInfo.InvariantCulture);
        foreach (InvocationExpressionSyntax call in method.DescendantNodes().OfType<InvocationExpressionSyntax>()) {
            if (call.Expression is not IdentifierNameSyntax name || !name.Identifier.Text.EndsWith("ReturnedElsewhere", StringComparison.Ordinal)
                || call.ArgumentList.Arguments is not [{ Expression: { } callerSegment }, { Expression: LiteralExpressionSyntax { Token.Value: int expected } }, ..]) {
                continue;
            }
            HashSet<ushort> offsets = [];
            foreach (ImplicitObjectCreationExpressionSyntax address in call.ArgumentList.Arguments[^1].DescendantNodes().OfType<ImplicitObjectCreationExpressionSyntax>()) {
                if (address.ArgumentList.Arguments is [{ Expression: { } returnSegment }, { Expression: LiteralExpressionSyntax { Token.Value: int offset } }]
                    && returnSegment.IsEquivalentTo(callerSegment, topLevel: false)) {
                    offsets.Add((ushort)offset);
                }
            }
            // Two versions of a function's code can hold the same call.
            if (redirectedReturns.TryGetValue((segment, (ushort)expected), out IReadOnlySet<ushort>? known)) {
                offsets.UnionWith(known);
            }
            redirectedReturns[(segment, (ushort)expected)] = offsets;
        }
    }

    private static string Override(string name, ushort segment, string parameter, string argument, string offset) => $$"""
            public override Action {{name}}({{parameter}}) {
                if (LiftHost.Current.EnterGenerated(0x{{segment:X4}}, {{offset}})) {
                    try {
                        return base.{{name}}({{argument}});
                    } finally {
                        LiftHost.Current.LeaveGenerated();
                    }
                }
                LiftHost.Current.RunOriginal(0x{{segment:X4}}, {{offset}});
                return Returned;
            }
        """;

    private static MetadataReference[] References() {
        string trusted = (string?)AppContext.GetData("TRUSTED_PLATFORM_ASSEMBLIES") ?? string.Empty;
        IEnumerable<string> loaded = AppDomain.CurrentDomain.GetAssemblies()
            .Where(assembly => !assembly.IsDynamic && !string.IsNullOrEmpty(assembly.Location))
            .Select(assembly => assembly.Location);
        string[] spice86 = Directory.GetFiles(AppContext.BaseDirectory, "Spice86*.dll");
        return trusted.Split(Path.PathSeparator, StringSplitOptions.RemoveEmptyEntries)
            .Concat(loaded)
            .Concat(spice86)
            .Append(typeof(LiftHost).Assembly.Location)
            .Distinct(StringComparer.OrdinalIgnoreCase)
            .Select(path => (MetadataReference)MetadataReference.CreateFromFile(path))
            .ToArray();
    }

    private const string Preamble = """
        namespace Spice86.Generated;

        using RefurbishedDinosaurs.LiftChecker;
        using Microsoft.Extensions.Logging;
        using Spice86.Core.CLI;
        using Spice86.Core.Emulator.Function;
        using Spice86.Core.Emulator.VM;
        using Spice86.Shared.Emulator.Memory;
        using System;
        using System.Collections.Generic;

        public sealed class LiftCheckedOverrides : CfgGeneratedOverrides {
            public LiftCheckedOverrides(IDictionary<SegmentedAddress, FunctionInformation> functionInformations,
                Machine machine, ILogger loggerService, Configuration configuration, ushort programStartSegment)
                : base(functionInformations, machine, loggerService, configuration, programStartSegment) {
            }
        """;

    private const string HooksSource = """
        namespace Spice86.Generated;

        using RefurbishedDinosaurs.LiftChecker;
        using Spice86.Core.Emulator.CPU.Exceptions;
        using Spice86.Shared.Emulator.Memory;
        using System;

        public partial class CfgGeneratedOverrides {
            protected Action LiftJump(ushort segment, ushort offset) {
                LiftHost.Current.Jump(segment, offset);
                return Returned;
            }

            protected Action LiftFault(CpuException exception, ushort faultCs, ushort faultIp) {
                SegmentedAddress handler = Machine.InterruptVectorTable[exception.InterruptVector];
                EnterCpuFaultHandler(faultCs, faultIp, handler);
                return LiftJump(handler.Segment, handler.Offset);
            }

            protected Action LiftVariant(Func<Action> variant) {
                LiftHost.Current.EnterVariant();
                return variant();
            }

            public void LiftInterruptCall(ushort expectedReturnCs, ushort expectedReturnIp, byte vectorNumber) {
                LiftHost.Current.Interrupt(vectorNumber);
                LiftHost.Current.BeginInterruptDispatch();
                try {
                    InterruptCall(expectedReturnCs, expectedReturnIp, vectorNumber);
                } finally {
                    LiftHost.Current.EndInterruptDispatch();
                }
            }

            public void LiftInterruptCall(ushort expectedReturnCs, ushort expectedReturnIp, byte vectorNumber,
                ushort handlerCs, ushort handlerIp, Func<int, Action> handler) {
                LiftHost.Current.Interrupt(vectorNumber);
                LiftHost.Current.BeginInterruptDispatch();
                try {
                    InterruptCall(expectedReturnCs, expectedReturnIp, vectorNumber, handlerCs, handlerIp, handler);
                } finally {
                    LiftHost.Current.EndInterruptDispatch();
                }
            }

            public bool LiftInterruptCallReturnedElsewhere(ushort expectedReturnCs, ushort expectedReturnIp, byte vectorNumber,
                Spice86.Shared.Emulator.Memory.SegmentedAddress[] redirectedReturns) {
                LiftHost.Current.Interrupt(vectorNumber);
                LiftHost.Current.BeginInterruptDispatch();
                try {
                    return InterruptCallReturnedElsewhere(expectedReturnCs, expectedReturnIp, vectorNumber, redirectedReturns);
                } finally {
                    LiftHost.Current.EndInterruptDispatch();
                }
            }
        }
        """;

    /// <summary>Reports each interrupt InterruptCall raises before it raises it, and turns jumps into other functions into LiftJump and into another version of the same function into LiftVariant.</summary>
    private sealed class InterruptRewriter : CSharpSyntaxRewriter {
        /// <summary>
        /// <c>return other();</c> in a generated function is a jump to another function's code. It
        /// becomes a call of LiftJump, which runs that code as the original's. A jump to a method with
        /// several entries passes the entry's offset, or 0 for its first one.
        /// For a function whose first instruction changed during the record, the generator prints one method
        /// per version of the code and a method that picks the one memory holds. All of them have the
        /// function's address, and a return of one is the function's own code going on.
        /// </summary>
        public override SyntaxNode? VisitReturnStatement(ReturnStatementSyntax node) {
            if (node.Expression is InvocationExpressionSyntax { Expression: IdentifierNameSyntax target, ArgumentList.Arguments: { Count: <= 1 } arguments }
                && MethodName().Match(target.Identifier.Text) is { Success: true } match) {
                bool variant = node.FirstAncestorOrSelf<MethodDeclarationSyntax>() is { } method
                    && target.Identifier.Text != method.Identifier.Text
                    && MethodName().Match(method.Identifier.Text) is { Success: true } own
                    && own.Groups["segment"].Value == match.Groups["segment"].Value
                    && own.Groups["offset"].Value == EntryOffset(match, arguments.FirstOrDefault());
                ExpressionSyntax jump = variant
                    ? SyntaxFactory.ParseExpression($"LiftVariant(() => {node.Expression})")
                    : LiftJump(match, arguments.FirstOrDefault());
                return node.WithExpression(jump.WithTriviaFrom(node.Expression));
            }
            return base.VisitReturnStatement(node);
        }

        /// <summary>
        /// <c>if (JumpDispatcher.Jump(otherEntry, 0x0000)) { ... }</c> is the form the generator prints for a
        /// jump between functions that jump to each other. It is a jump to another function's code too.
        /// </summary>
        public override SyntaxNode? VisitIfStatement(IfStatementSyntax node) {
            if (node.Condition is InvocationExpressionSyntax { Expression: MemberAccessExpressionSyntax {
                    Expression: IdentifierNameSyntax { Identifier.Text: "JumpDispatcher" }, Name.Identifier.Text: "Jump" },
                    ArgumentList.Arguments: [{ Expression: IdentifierNameSyntax target }, var entry] }
                && MethodName().Match(EntryField().Replace(target.Identifier.Text, "")) is { Success: true } match) {
                return SyntaxFactory.ReturnStatement(LiftJump(match, entry).WithLeadingTrivia(SyntaxFactory.Space)).WithTriviaFrom(node);
            }
            return base.VisitIfStatement(node);
        }

        private static ExpressionSyntax LiftJump(Match target, ArgumentSyntax? entry) =>
            SyntaxFactory.ParseExpression($"LiftJump(0x{target.Groups["segment"].Value}, 0x{EntryOffset(target, entry)})");

        /// <summary>The offset a jump enters a method at: the literal it passes, or the method's own for none or 0.</summary>
        private static string EntryOffset(Match target, ArgumentSyntax? entry) =>
            entry?.Expression is LiteralExpressionSyntax { Token.Value: int and not 0 and int offset }
                ? offset.ToString("X4", CultureInfo.InvariantCulture)
                : target.Groups["offset"].Value;

        public override SyntaxNode? VisitInvocationExpression(InvocationExpressionSyntax node) {
            InvocationExpressionSyntax visited = (InvocationExpressionSyntax)base.VisitInvocationExpression(node)!;
            if (visited.Expression is IdentifierNameSyntax { Identifier.Text: "InterruptCallReturnedElsewhere" }
                || (visited.Expression is IdentifierNameSyntax { Identifier.Text: "InterruptCall" }
                    && visited.ArgumentList.Arguments.Count != 4)) {
                // InterruptCall(cs, ip, targetCs, function) has no vector; it is left as it is and
                // shows up as a call of the handler.
                string name = ((IdentifierNameSyntax)visited.Expression).Identifier.Text;
                return visited.WithExpression(SyntaxFactory.IdentifierName("Lift" + name));
            }
            if (visited.Expression is IdentifierNameSyntax { Identifier.Text: "DispatchCpuFault" }) {
                // A fault leaves the function for the handler, and the generator prints the code the
                // handler goes back to as another function: a jump, as the original's copy logs it.
                return visited.WithExpression(SyntaxFactory.IdentifierName("LiftFault"))
                    .WithArgumentList(SyntaxFactory.ArgumentList(SyntaxFactory.SeparatedList(visited.ArgumentList.Arguments.Take(3))));
            }
            return visited;
        }
    }
}
