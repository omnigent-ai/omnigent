# Templates

A template is a space made to be the starting point for other people's spaces. A person who can use it
gets its published page and, by default, its sample data, never this space's records. Its owner publishes it, so your
part ends with a revision the owner can review.

## Making one from a space

1. Read the source. `sys_space_describe` gives its guide, collections, rules and actions, and
   `sys_space_revision_get` without `revision_id` gives its published page. Don't read its records. Only
   when the person asks for real sample data, list them with `sys_space_records`, which follows the space's
   normal `data.read` rules.
2. Create the template with `sys_space_create`: `name` from the source's name and `as_template` `true`.
   Leave the source as it is.
3. Write a generalized revision on the template with `sys_space_revision_create`. Start from the source's
   page, collections, scopes, rules, actions and guide. Then:
   - Remove names, IDs, URLs, emails, file paths and hard-coded choices such as a team, a region or a
     title. Put a neutral word in their place.
   - Where the next owner must supply something, add a setup section to the page. It saves the answers to
     the page's own records and never starts an action or agent work by itself.
   - Write `collection_defaults` as made-up records shaped like the source's data, and say in the guide
     that they are sample data.
   - Don't add records to the template itself: people who use it get the defaults only.
4. Don't call `sys_space_publish`. The call is refused for a template: its owner publishes it after review.
5. Tell the person the template is ready to review. In the chat, list what you removed or made generic,
   what the setup step asks, and that the sample data is made up.

To change a template later, write a new revision the same way and leave it unpublished for the owner.
