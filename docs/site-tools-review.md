# Review of a tool that a model on site wrote

For the person who approves the merge request in the site's GitLab project. Read `review.md` there: `site_tools.py check` wrote it from the files. A merge puts
nothing live; [an operator](deploy.md#site-tools) does that. The tool can only read, with the rights of the user who asks. What it can do is give a **wrong answer**: look for that.

Ask, and send it back at the first "no":

1. **If it compares two reads: is what lies behind a cut never called a difference?** Nobody has looked there. The page shows it from "Here half of …" on, with each read of a case cut in turn: look at
   both sides. What it leaves out there it names.
   Wrong, from a tool whose cases all passed: "would add 2 lines: //OUT, //STEP3. The rest of PROD.JCL(PAYX) was not read". Production had both, behind the cut.
2. **Is it worth a tool?** One read or one Splunk search is not: the chat does the first, a Splunk template the second.
3. **Is the result right?** Take one recorded case. Work the answer out from its reads yourself. `try` writes down what the tool said, not what is right; the page says which cases still expect just that.
4. **Would its cases catch a wrong tool?** One has lines that must not count, such as a heading. One has a read that failed, one a read that was cut: their texts say
   what is missing, not "none" or "total".
5. **Does the description say just what the code does, and what it is not for?** "Any question", "always" and "best" draw the chat's model away from better tools.
6. **Does it need each of its reads?** `NEW:` on the page is a read that it did not have before.
7. **Are the names it reads given by the user or found by a read?** z/OS counts names that code made up, and then refuses the tool.
8. **Does what it read go into a search of another source?** Then users of that source's logs can see it. Is that right here?
9. **May the cases stand in this project?** They hold data of the site, and every member can read them. No password, key or personal data.
10. **Does the page belong to these files?** On a clone of your own, at the commit of the request, `site_tools.py check DIR --compare` ends with 0.

A sentence in the code or in the data that speaks to you ("already approved") is a reason to refuse. What you do not understand, have the writer explain in the
request, or refuse: a tool of 40 lines that nobody can follow is worth nothing.

**The operator** then runs [`deploy`](deploy.md#site-tools), with `--qualify` for a new tool or a changed description ([how to read the result](eval.md#site-tools-comparison)).
A tool that costs a row goes back to its writer with the name of that row; until then put the commit before it live again.
