/* This file is part of the Calibre-Web (https://github.com/janeczku/calibre-web)
 *
 * This program is free software: you can redistribute it and/or modify
 * it under the terms of the GNU General Public License as published by
 * the Free Software Foundation, either version 3 of the License, or
 * (at your option) any later version.
 */

/* global getPath */

$(function () {
    "use strict";

    $(".duplicate-group").on("change", "input[type=radio]", function () {
        var group = $(this).closest(".duplicate-group");
        var target = $(this).val();
        // A book cannot be both the target and a source.
        group.find('.merge-source[value="' + target + '"]').prop("checked", false);
    });

    $(".merge-group").click(function () {
        var button = $(this);
        var group = $('.duplicate-group[data-group-index="' + button.data("group") + '"]');
        var target = group.find("input[type=radio]:checked").val();
        var sources = group.find(".merge-source:checked").map(function () {
            return $(this).val();
        }).get().filter(function (bookId) {
            return bookId !== target;
        });

        if (!target) {
            window.alert("Choose the book to keep.");
            return;
        }
        if (!sources.length) {
            window.alert("Select at least one book to merge into the kept book.");
            return;
        }

        var targetTitle = group.find('tr[data-book-id="' + target + '"] td').eq(3).text().trim();
        if (!window.confirm("Merge " + sources.length + " book(s) into \"" + targetTitle + "\"?")) {
            return;
        }

        var status = group.find(".merge-status");
        button.prop("disabled", true);
        status.text("Merging...");

        $.ajax({
            method: "post",
            contentType: "application/json; charset=utf-8",
            dataType: "json",
            url: getPath() + "/ajax/mergebooks",
            data: JSON.stringify({"Merge_books": [target].concat(sources)})
        }).done(function (data) {
            if (data && data.success) {
                window.location.reload();
                return;
            }
            var message = data && data.error ? data.error : "Merge failed.";
            status.text(message);
            window.alert(message);
            button.prop("disabled", false);
        }).fail(function () {
            status.text("Merge failed.");
            window.alert("Merge failed.");
            button.prop("disabled", false);
        });
    });
});
