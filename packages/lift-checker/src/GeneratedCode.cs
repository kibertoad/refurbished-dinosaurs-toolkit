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
internal sealed record GeneratedFunction(string Method, ushort Segment, ushort Offset, bool Typed);

/// <summary>
/// The generator's C# for one executable, compiled for the check. It must come from a check build
/// (<c>--GeneratedCodeCheckBuild</c>), whose direct calls of DOS and BIOS services report themselves to
/// Spice86's service call observer. Two changes are made to it before compiling, and neither changes
/// what it computes: each InterruptCall reports the interrupt to the checker first, and a subclass
/// overrides every generated function so that, except for the function under check, it runs the
/// original's code from the function's own address.
/// </summary>
internal sealed partial class GeneratedCode {
    private const string ClassName = "CfgGeneratedOverrides";
    private const string SubclassName = "LiftCheckedOverrides";

    [GeneratedRegex(@"^(?<name>.+)_(?<segment>[0-9A-F]{4})_(?<offset>[0-9A-F]{4})_(?<linear>[0-9A-F]{5})(?<asm>_Asm)?$")]
    private static partial Regex MethodName();

    /// <summary>The statement a check build prints before each direct service call.</summary>
    private const string ServiceCalled = "ServiceCalled(";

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
        bool checkBuild = false;
        foreach (string file in Directory.GetFiles(directory, "*.cs").Order(StringComparer.Ordinal)) {
            if (Path.GetFileName(file) == "Program.cs") {
                continue;
            }
            string source = File.ReadAllText(file);
            checkBuild |= source.Contains(ServiceCalled, StringComparison.Ordinal);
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
        if (!checkBuild) {
            throw new InvalidDataException(
                $"{directory} has no {ServiceCalled} statement, so it is not a check build and its direct service calls would go unseen: run record again");
        }
        HashSet<string> typed = methods
            .Where(method => !IsActionWithoutParameters(method))
            .Select(method => method.Identifier.Text)
            .ToHashSet();
        StringBuilder subclass = new();
        subclass.AppendLine(Preamble);
        foreach (MethodDeclarationSyntax method in methods) {
            Match match = MethodName().Match(method.Identifier.Text);
            string name = method.Identifier.Text;
            ushort segment = ushort.Parse(match.Groups["segment"].Value, NumberStyles.HexNumber, CultureInfo.InvariantCulture);
            ushort offset = ushort.Parse(match.Groups["offset"].Value, NumberStyles.HexNumber, CultureInfo.InvariantCulture);
            bool isAsmWrapper = match.Groups["asm"].Success && typed.Contains(name[..^"_Asm".Length]);
            if (isAsmWrapper) {
                // The wrapper only moves registers into the typed method and back; the typed method is
                // the one overridden.
                continue;
            }
            bool isTyped = !IsActionWithoutParameters(method);
            functions.Add(new GeneratedFunction(name, segment, offset, isTyped));
            subclass.AppendLine(isTyped ? TypedOverride(method, segment, offset) : ActionOverride(name, segment, offset));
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

    private static bool IsActionWithoutParameters(MethodDeclarationSyntax method) =>
        method.ReturnType.ToString() == "Action" && method.ParameterList.Parameters.Count == 0;

    private static string ActionOverride(string name, ushort segment, ushort offset) => $$"""
            public override Action {{name}}() {
                if (LiftHost.Current.EnterGenerated(0x{{segment:X4}}, 0x{{offset:X4}})) {
                    try {
                        return base.{{name}}();
                    } finally {
                        LiftHost.Current.LeaveGenerated();
                    }
                }
                LiftHost.Current.RunOriginal(0x{{segment:X4}}, 0x{{offset:X4}});
                return Returned;
            }
        """;

    private static string TypedOverride(MethodDeclarationSyntax method, ushort segment, ushort offset) {
        string name = method.Identifier.Text;
        string returnType = method.ReturnType.ToString();
        string parameters = method.ParameterList.ToString();
        string arguments = string.Join(", ", method.ParameterList.Parameters.Select(parameter => parameter.Identifier.Text));
        StringBuilder body = new();
        foreach (ParameterSyntax parameter in method.ParameterList.Parameters) {
            body.AppendLine($"        {Register(parameter.Identifier.Text)} = {parameter.Identifier.Text};");
        }
        body.AppendLine($"        LiftHost.Current.RunOriginal(0x{segment:X4}, 0x{offset:X4});");
        string baseCall = $"base.{name}({arguments})";
        string generatedBranch;
        if (method.ReturnType is TupleTypeSyntax tuple) {
            string values = string.Join(", ", tuple.Elements.Select(element => Register(element.Identifier.Text)));
            body.AppendLine($"        return ({values});");
            generatedBranch = $"return {baseCall};";
        } else if (returnType == "void") {
            generatedBranch = $"{baseCall}; return;";
        } else {
            string output = SingleOutput(method)
                ?? throw new NotSupportedException($"{name} returns {returnType} and its summary names no single output");
            body.AppendLine($"        return {output};");
            generatedBranch = $"return {baseCall};";
        }
        return $$"""
                public override {{returnType}} {{name}}{{parameters}} {
                    if (LiftHost.Current.EnterGenerated(0x{{segment:X4}}, 0x{{offset:X4}})) {
                        try {
                            {{generatedBranch}}
                        } finally {
                            LiftHost.Current.LeaveGenerated();
                        }
                    }
            {{body}}    }
            """;
    }

    /// <summary>The register or flag property a typed method's parameter or tuple element names.</summary>
    private static string Register(string name) {
        if (name.EndsWith("Flag", StringComparison.Ordinal)) {
            return char.ToUpperInvariant(name[0]) + name[1..];
        }
        return name.ToUpperInvariant();
    }

    private static string? SingleOutput(MethodDeclarationSyntax method) {
        string trivia = method.GetLeadingTrivia().ToFullString();
        Match match = Regex.Match(trivia, @"Outputs:\s*(?<register>[A-Za-z]+)\.");
        return match.Success ? match.Groups["register"].Value : null;
    }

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
        /// becomes a call of LiftJump, which runs that code as the original's.
        /// </summary>
        public override SyntaxNode? VisitReturnStatement(ReturnStatementSyntax node) {
            if (node.Expression is InvocationExpressionSyntax { Expression: IdentifierNameSyntax target, ArgumentList.Arguments.Count: 0 }
                && MethodName().Match(target.Identifier.Text) is { Success: true } match) {
                ExpressionSyntax jump = SyntaxFactory.ParseExpression(
                    $"LiftJump(0x{match.Groups["segment"].Value}, 0x{match.Groups["offset"].Value})");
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
