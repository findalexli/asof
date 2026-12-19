import warnings

# surt ships regexes with invalid escapes (harmless); keep logs clean.
warnings.filterwarnings("ignore", category=SyntaxWarning, module=r"surt(\..*)?")
warnings.filterwarnings("ignore", category=SyntaxWarning, message=r"invalid escape sequence")
