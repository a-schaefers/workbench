-- | Operand readers for Kernel.Gate (kernel/BOUNDARY.md, *Modules*): what a command writes
-- | (`writesOf`), removes or moves away (`removesOf`), and `wb patch send`'s words (`sendOf`).
module Kernel.Gate.Targets (Write, Send, noSend, writesOf, removesOf, sendOf, startsWith) where

import Prelude

import Control.Alt ((<|>))
import Data.Array as A
import Data.Maybe (Maybe(..), fromMaybe, isJust, maybe)
import Data.String.CodeUnits as S
import Data.String.Pattern (Pattern(..))

type Write = { to :: String, names :: Array String }

type Send =
  { slug :: String
  , title :: String
  , titled :: Boolean
  , bodyFile :: String
  , filed :: Boolean
  , draft :: Boolean
  , anyway :: Boolean
  , lack :: String
  }

startsWith :: String -> String -> Boolean
startsWith p s = isJust (S.stripPrefix (Pattern p) s)

-- | What tee, dd and the copy-like commands write: tee's files, dd's of=, a copy's last operand or
-- | its -t directory (a file of each source's name)
writesOf :: String -> Array String -> Array Write
writesOf cmd args
  | cmd == "tee" = map (\to -> { to, names: [] }) (A.filter (not <<< startsWith "-") args)
  | cmd == "dd" = A.mapMaybe (\a -> (\to -> { to, names: [] }) <$> S.stripPrefix (Pattern "of=") a) args
  | A.elem cmd [ "cp", "mv", "install", "ln", "rsync" ] =
      let
        r = scanArgs [ "-S", "--suffix", "-m", "--mode", "-o", "--owner", "-g", "--group" ] true args
      in
        case r.dir of
          Just to -> [ { to, names: r.ops } ]
          Nothing -> case A.unsnoc r.ops of
            Just { init, last } | A.length init > 0 -> [ { to: last, names: init } ]
            _ -> []
  | otherwise = []

-- | The operands a command removes or moves away (`rm`, `unlink`, `shred`, `truncate`, `mv`
-- | sources): all positional operands except `mv`'s destination when `-t`/`--target-directory` is
-- | not given. Wrappers (`env`, `command`, `timeout`, `VAR=1`, …) are already unwrapped by `gateOf`.
removesOf :: String -> Array String -> Array String
removesOf cmd rest =
  if not (A.elem cmd [ "rm", "unlink", "shred", "truncate", "mv" ]) then []
  else
    let
      r = scanArgs (if cmd == "mv" then [ "-S", "--suffix" ] else []) (cmd == "mv") rest
    in
      if cmd /= "mv" || r.target then r.ops
      else maybe [] _.init (A.unsnoc r.ops)

scanArgs :: Array String -> Boolean -> Array String -> { ops :: Array String, dir :: Maybe String, target :: Boolean }
scanArgs valued hasTarget args = go 0 [] Nothing false
  where
  go j ops dir target = case A.index args j of
    Nothing -> { ops, dir, target }
    Just a ->
      if a == "--" then { ops: ops <> A.drop (j + 1) args, dir, target }
      else if hasTarget && (a == "-t" || a == "--target-directory") then go (j + 2) ops (A.index args (j + 1)) true
      else case if hasTarget then S.stripPrefix (Pattern "--target-directory=") a else Nothing of
        Just d -> go (j + 1) ops (Just d) true
        Nothing ->
          if A.elem a valued then go (j + 2) ops dir target
          else if startsWith "-" a then go (j + 1) ops dir target
          else go (j + 1) (A.snoc ops a) dir target

-- | wb patch send's own words: its slug, --title and --body-file (the last given, as argparse takes
-- | them; wb refuses abbreviations, so only these spellings count), --draft, --anyway. `lack`, what
-- | keeps the dialog from showing what it sends: `slug`, `title`, `bodyFile`, `shell` (a `$` or a
-- | backtick in --title or --body-file, whose value only the shell knows), or "" (#1005).
sendOf :: Array String -> Send
sendOf rest = done (go 0 { slug: Nothing, title: Nothing, file: Nothing, draft: false, anyway: false })
  where
  go j st = case A.index rest j of
    Nothing -> st
    Just a
      | a == "--" -> st { slug = st.slug <|> A.index rest (j + 1) }
      | a == "--title" -> go (j + 2) st { title = A.index rest (j + 1) }
      | a == "--body-file" -> go (j + 2) st { file = A.index rest (j + 1) }
      | Just t <- S.stripPrefix (Pattern "--title=") a -> go (j + 1) st { title = Just t }
      | Just f <- S.stripPrefix (Pattern "--body-file=") a -> go (j + 1) st { file = Just f }
      | a == "--draft" -> go (j + 1) st { draft = true }
      | a == "--anyway" -> go (j + 1) st { anyway = true }
      | not (startsWith "-" a) -> go (j + 1) st { slug = st.slug <|> Just a }
      | otherwise -> go (j + 1) st
  done st =
    let
      s = fromMaybe "" st.slug
      t = fromMaybe "" st.title
      f = fromMaybe "" st.file
      shell x = S.contains (Pattern "$") x || S.contains (Pattern "`") x
    in
      { slug: s
      , title: t
      , titled: isJust st.title
      , bodyFile: f
      , filed: isJust st.file
      , draft: st.draft
      , anyway: st.anyway
      , lack: if s == "" then "slug"
        else if not (isJust st.title) then "title"
        else if not (isJust st.file) then "bodyFile"
        else if shell t || shell f then "shell"
        else ""
      }

noSend :: Send
noSend = { slug: "", title: "", titled: false, bodyFile: "", filed: false, draft: false, anyway: false, lack: "" }
