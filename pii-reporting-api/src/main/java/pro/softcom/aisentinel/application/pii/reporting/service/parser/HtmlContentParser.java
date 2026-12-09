package pro.softcom.aisentinel.application.pii.reporting.service.parser;

import com.google.re2j.Matcher;
import com.google.re2j.Pattern;
import org.jsoup.Jsoup;
import org.jsoup.nodes.Document;
import org.jsoup.nodes.Element;
import org.jsoup.parser.ParseSettings;
import org.jsoup.parser.Parser;
import pro.softcom.aisentinel.domain.confluence.extraction.ExtractedContent;

/**
 * Parser for HTML content where logical lines are delimited by block-level tags.
 * <p>
 * Block-level tags that create visual line breaks include:
 * - Paragraphs: p, div, section, article
 * - Headers: h1-h6
 * - Lists: li, ul, ol
 * - Tables: tr, td, th
 * - Line breaks: br
 * - And many others handled automatically by Jsoup
 * <p>
 * Uses Jsoup to clean HTML tags and convert to readable text.
 */
public class HtmlContentParser implements ContentParser {

    /**
     * Pattern to match HTML block-level tags that create visual line breaks.
     * Jsoup handles all standard HTML tags, but we use regex for startingPosition finding.
     */
    private static final Pattern BLOCK_TAGS = Pattern.compile(
        "(?i)</?(?:p|div|section|article|header|footer|nav|aside|blockquote|pre|table|ul|li|ol|dl|dt|dd|tr|td|th|h\\d)[^>]*>|<br/?>"
    );

    private static final Pattern CONFLUENCE_STORAGE_TAG = Pattern.compile("(?i)<(?:ac|ri):");
    private static final Pattern SPACES_AROUND_NEWLINES = Pattern.compile("[ \\t]*\\n[ \\t]*");
    private static final Pattern MULTIPLE_NEWLINES = Pattern.compile("\\n{2,}");
    private static final Pattern MULTIPLE_SPACES = Pattern.compile("[ \\t]{2,}");

    @Override
    public int findLineStart(String source, int position) {
        int safePosition = Math.clamp(position, 0, source.length());

        // Find the last block tag or newline before the startingPosition
        int lastBreak = 0;

        // Check for block tags
        Matcher matcher = BLOCK_TAGS.matcher(source);
        while (matcher.find() && matcher.end() <= safePosition) {
            lastBreak = matcher.end();
        }

        // Also consider newline characters
        int lastNewline = source.lastIndexOf('\n', safePosition);
        if (lastNewline >= 0 && lastNewline + 1 > lastBreak) {
            lastBreak = lastNewline + 1;
        }

        return lastBreak;
    }

    @Override
    public int findLineEnd(String source, int position) {
        int safePosition = Math.clamp(position, 0, source.length());

        // Find the next block tag or newline after the startingPosition
        Matcher matcher = BLOCK_TAGS.matcher(source);
        int nextBlockTag = matcher.find(safePosition) ? matcher.start() : source.length();
        int nextNewline = source.indexOf('\n', safePosition);

        // Return the closest boundary
        if (nextNewline >= 0 && nextNewline < nextBlockTag) {
            return nextNewline;
        }

        return nextBlockTag;
    }

    @Override
    public String cleanText(String text) {
        if (text == null || text.isEmpty()) {
            return text;
        }

        try {
            Document doc = parseMarkup(text);

            // Configure output settings to avoid extra formatting
            doc.outputSettings(new Document.OutputSettings().prettyPrint(false));

            // Remove Confluence storage format metadata elements (macro parameters, resource identifiers)
            removeConfluenceMetadataElements(doc);

            // Line breaks
            doc.select("br").append("\\n");

            // Paragraphs and divisions
            doc.select("p").prepend("\\n").append("\\n");
            doc.select("div").append("\\n");
            doc.select("section").append("\\n");
            doc.select("article").append("\\n");

            // Headers
            doc.select("h1, h2, h3, h4, h5, h6").prepend("\\n").append("\\n");

            // Lists
            doc.select("ul").prepend("\\n").append("\\n");
            doc.select("ol").prepend("\\n").append("\\n");
            doc.select("li").prepend("\\n");
            doc.select("dl").prepend("\\n").append("\\n");
            doc.select("dt").prepend("\\n");
            doc.select("dd").prepend("\\n");

            // Tables
            doc.select("table").prepend("\\n").append("\\n");
            doc.select("tr").append("\\n");
            doc.select("td").append(" "); // Space between cells
            doc.select("th").append(" ");

            // Semantic elements
            doc.select("header").append("\\n");
            doc.select("footer").append("\\n");
            doc.select("nav").append("\\n");
            doc.select("aside").append("\\n");

            // Block quotes and pre
            doc.select("blockquote").prepend("\\n").append("\\n");
            doc.select("pre").prepend("\\n").append("\\n");

            // Extract text content
            String cleaned = doc.text();

            // Convert escaped newlines back to actual newlines
            cleaned = cleaned.replace("\\n", "\n");

            // Normalize whitespace: collapse multiple newlines/spaces into single newline
            // This prevents patterns like "\n \n \n" that confuse PII detection models
            // Uses RE2J (linear-time engine) to guarantee no ReDoS vulnerability
            cleaned = SPACES_AROUND_NEWLINES.matcher(cleaned).replaceAll("\n");
            cleaned = MULTIPLE_NEWLINES.matcher(cleaned).replaceAll("\n\n");
            cleaned = MULTIPLE_SPACES.matcher(cleaned).replaceAll(" ");

            return cleaned.trim();
        } catch (Exception _) {
            // Fallback: return original text if Jsoup parsing fails
            return text;
        }
    }

    @Override
    public ContentType getContentType() {
        return ContentType.HTML;
    }

    public ExtractedContent extractContent(String html) {
        if (html == null || html.isEmpty()) {
            return ExtractedContent.identity("");
        }
        try {
            Document document = parseMarkup(html);
            removeConfluenceMetadataElements(document);
            return HtmlTableContextualizer.extract(document, this);
        } catch (RuntimeException _) {
            Document document = parseMarkup(html);
            Element body = document.selectFirst("html > body, html > frameset");
            return HtmlTableContextualizer.isolateCells(body == null ? document : body, this);
        }
    }

    private static Document parseMarkup(String markup) {
        if (CONFLUENCE_STORAGE_TAG.matcher(markup).find()) {
            // HTML parsing drops CDATA and ignores self-closing syntax on Confluence storage tags.
            return Jsoup.parse(markup, "", Parser.xmlParser().settings(ParseSettings.htmlDefault));
        }
        return Jsoup.parse(markup);
    }

    private static void removeConfluenceMetadataElements(Document doc) {
        doc.getAllElements().stream()
            .filter(el -> isConfluenceMetadata(el.tagName()))
            .toList()
            .forEach(Element::remove);
    }

    private static boolean isConfluenceMetadata(String tagName) {
        return tagName.equals("ac:parameter")
            || tagName.equals("ac:image")
            || tagName.equals("ac:emoticon")
            || tagName.startsWith("ri:");
    }
}
