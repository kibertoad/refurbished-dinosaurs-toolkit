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

    /// <summary>What the generator's header comment says in code at its Exact level.</summary>
    private const string ExactLevel = "Fidelity: Exact";

    private GeneratedCode(Assembly assembly, IReadOnlyList<GeneratedFunction> functions) {
        Assembly = assembly;
        Functions = functions;
    }

    public Assembly Assembly { get; }
    public IReadOnlyList<GeneratedFunction> Functions { get; }
    public Type OverridesType => Assembly.GetType("Spice86.Generated." + SubclassName)!;

    public static GeneratedCode Compile(string directory) {
        List<SyntaxTree> trees = [];
        List<GeneratedFunction> functions = [];
        List<MethodDeclarationSyntax> methods = [];
        CSharpParseOptions parseOptions = CSharpParseOptions.Default.WithLanguageVersion(LanguageVersion.Preview);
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
        return new GeneratedCode(assembly, functions);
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
        using System;

        public partial class CfgGeneratedOverrides {
            protected Action LiftJump(ushort segment, ushort offset) {
                LiftHost.Current.Jump(segment, offset);
                return Returned;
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

    /// <summary>Reports each interrupt InterruptCall raises before it raises it, and turns jumps into other functions into LiftJump.</summary>
    private sealed class InterruptRewriter : CSharpSyntaxRewriter {
        /// <summary>
        /// <c>return other();</c> in a generated function is a jump to another function's code. It
        /// becomes a call of LiftJump, which runs that code as the original's. A jump to a method with
        /// several entries passes the entry's offset, or 0 for its first one.
        /// </summary>
        public override SyntaxNode? VisitReturnStatement(ReturnStatementSyntax node) {
            if (node.Expression is InvocationExpressionSyntax { Expression: IdentifierNameSyntax target, ArgumentList.Arguments: { Count: <= 1 } arguments }
                && MethodName().Match(target.Identifier.Text) is { Success: true } match) {
                string offset = arguments is [{ Expression: LiteralExpressionSyntax { Token.Value: int and not 0 and int entry } }]
                    ? $"{entry:X4}"
                    : match.Groups["offset"].Value;
                ExpressionSyntax jump = SyntaxFactory.ParseExpression(
                    $"LiftJump(0x{match.Groups["segment"].Value}, 0x{offset})");
                return node.WithExpression(jump.WithTriviaFrom(node.Expression));
            }
            return base.VisitReturnStatement(node);
        }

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
            return visited;
        }
    }
}
